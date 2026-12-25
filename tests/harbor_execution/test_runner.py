"""Real finite runner processes; no Docker daemon or external packages."""
import hashlib
import json
import io
import errno
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from harbor_execution import runner


def _call(tmp_path, script, *, seconds=5, log_bytes=4096, execution_deadline=None):
    root = tmp_path / "original-call"
    request = dict(call_id="original-call", container_id="a" * 64, entry="science.py", arguments=[],
                   python_argv=[sys.executable, "-B", "-u"], deadline_epoch=time.time() + seconds,
                   max_log_bytes=log_bytes)
    if execution_deadline is not None:
        request['execution_deadline'] = execution_deadline
    assert runner.prepare(root, request)
    (root / "code/science.py").write_text(script)
    shutil.copyfile(runner.__file__, root / "control/runner.py")
    return root


def _command(root, operation, *args):
    result = subprocess.run([sys.executable, "-B", str(root / "control/runner.py"), operation,
                             "--call-root", str(root), *args], capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _terminal(root, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        state = _command(root, "status")
        if state["state"] in ("succeeded", "failed", "cancelled"):
            assert state["cleanup_confirmed"] is True
            return state
        time.sleep(.03)
    raise AssertionError("finite runner did not publish a cleaned terminal receipt")


def _stop(root):
    if (root / "control/identity.json").exists():
        _command(root, "cancel")
        _terminal(root)


@pytest.mark.process_e2e
def test_native_launch_records_real_exit_cwd_raw_logs_and_output(tmp_path):
    root = _call(tmp_path, "import json,os,pathlib,sys\n"
                 "assert pathlib.Path.cwd().name == 'work'\n"
                 "pathlib.Path('artifacts').mkdir()\n"
                 "pathlib.Path('artifacts/result.json').write_text(json.dumps({'ok': True}))\n"
                 "print('native stdout');print('native stderr',file=sys.stderr)\n")
    try:
        launched = _command(root, "launch")
        terminal = _terminal(root)
        assert launched["call_id"] == terminal["call_id"] == "original-call"
        assert terminal["state"] == "succeeded" and terminal["returncode"] == 0
        assert terminal["native_identity"]["science"]["pid"] != terminal["native_identity"]["supervisor"]["pid"]
        assert terminal["native_identity"]["science"]["start_ticks"] > 0
        assert (root / "control/stdout.raw").read_bytes() == b"native stdout\n"
        assert (root / "control/stderr.raw").read_bytes() == b"native stderr\n"
        assert json.loads((root / "work/artifacts/result.json").read_text()) == {"ok": True}
    finally:
        _stop(root)


@pytest.mark.process_e2e
def test_duplicate_launch_uses_original_claim_and_does_not_execute_twice(tmp_path):
    root = _call(tmp_path, "import pathlib,time\n"
                 "p=pathlib.Path('count');p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
                 "time.sleep(.3)\n")
    try:
        first = _command(root, "launch")
        original_deadline = first["deadline_epoch"]
        again = _command(root, "launch")
        terminal = _terminal(root)
        assert first["native_identity"]["supervisor"] == again["native_identity"]["supervisor"]
        assert terminal["deadline_epoch"] == original_deadline
        assert (root / "work/count").read_text() == "x"
        assert not runner.prepare(root, runner.read_json(root / "control/request.json"))
        assert _command(root, "launch")["native_identity"] == terminal["native_identity"]
    finally:
        _stop(root)


@pytest.mark.process_e2e
def test_unknown_claim_cannot_be_relaunched_and_status_does_not_take_launch_lock(tmp_path):
    import fcntl
    root = _call(tmp_path, "raise AssertionError('must not run')\n")
    runner.atomic_json(root / "control/launch.json", {"call_id": "original-call", "claimed_at": time.time()})
    with (root / "control/launch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _command(root, "status")["state"] == "unknown"
    assert _command(root, "launch")["state"] == "unknown"
    assert not (root / "control/identity.json").exists()


@pytest.mark.process_e2e
def test_cancel_stops_original_science_and_setsid_descendant(tmp_path):
    root = _call(tmp_path, "import pathlib,subprocess,sys,time\n"
                 "p=subprocess.Popen([sys.executable,'-c',\"import os,pathlib,signal,time;os.setsid();"
                 "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                 "pathlib.Path('descendant.ready').write_text('ready');time.sleep(30)\"])\n"
                 "pathlib.Path('descendant.pid').write_text(str(p.pid))\n"
                 "time.sleep(30)\n")
    try:
        _command(root, "launch")
        until = time.monotonic() + 3
        while not (root / "work/descendant.ready").exists() and time.monotonic() < until:
            time.sleep(.02)
        assert (root / "work/descendant.ready").exists()
        pid = int((root / "work/descendant.pid").read_text())
        descendant = runner.process_identity(pid)
        assert _command(root, "cancel")["state"] in ("cancelling", "cancelled")
        terminal = _terminal(root)
        assert terminal["state"] == "cancelled"
        assert terminal["returncode"] is not None and terminal["returncode"] != 0
        assert not runner.process_matches(descendant)
    finally:
        _stop(root)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper")
def test_fast_exit_with_detached_child_survives_empty_snapshot(tmp_path):
    root = _call(tmp_path, """
import pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'],
    start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pathlib.Path('descendant.pid').write_text(str(child.pid))
""")
    # Miss the first scan as the child is reparented. Neither pipe has
    # remaining writers, but waitpid still reports a live child.
    path = root / "control/runner.py"
    source = path.read_text()
    scan = "def _owned_descendants():"
    assert source.count(scan) == 1
    path.write_text(source.replace(scan, """
_first_scan = True
def _owned_descendants():
    global _first_scan
    if _first_scan:
        _first_scan = False
        return []
"""))
    try:
        _command(root, "launch")
        terminal = _terminal(root)
        assert terminal["state"] == "succeeded"
        pid = int((root / "work/descendant.pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        _stop(root)


@pytest.mark.process_e2e
def test_deadline_survives_client_exit_preserves_logs_and_bounds_descendants(tmp_path):
    root = _call(tmp_path, "import pathlib,subprocess,sys,time\n"
                 "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                 "pathlib.Path('descendant.pid').write_text(str(p.pid))\n"
                 "print('x'*20000,flush=True)\n"
                 "time.sleep(30)\n", seconds=.8, log_bytes=128)
    try:
        launched = _command(root, "launch")
        # The launch client has already exited. No host polling supplies the
        # scientific deadline to the independently finite supervisor.
        time.sleep(1)
        terminal = _terminal(root)
        assert terminal["state"] == "failed" and terminal["reason"] == "timeout"
        assert terminal["deadline_epoch"] == launched["deadline_epoch"]
        assert terminal["log_truncated"]["stdout"] is False
        assert (root / "control/stdout.raw").read_bytes() == b"x" * 20000 + b"\n"
        pid = int((root / "work/descendant.pid").read_text())
        try:
            assert runner.process_identity(pid)["state"] == "Z"
        except FileNotFoundError:
            pass
    finally:
        _stop(root)


@pytest.mark.process_e2e
@pytest.mark.parametrize('boot_bound', [False, True])
def test_original_research_cutoff_stops_native_after_client_exit_with_legacy_fallback(tmp_path, boot_bound):
    cutoff = (dict(boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        at_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + .8) if boot_bound else None)
    root = _call(tmp_path, "import pathlib,time\npathlib.Path('started').write_text('once')\ntime.sleep(30)\n",
        seconds=30 if boot_bound else .8, execution_deadline=cutoff)
    try:
        _command(root, 'launch')
        terminal = _terminal(root, timeout=4)
        assert terminal['state'] == 'failed' and terminal['reason'] == 'timeout'
        assert (root / 'work/started').read_text() == 'once'
        saved = runner.read_json(root / 'control/request.json')
        if boot_bound:
            assert saved['execution_deadline'] == cutoff
            # The independent research cutoff stopped science while the
            # original total epoch still permits authorized result collection.
            assert saved['deadline_epoch'] - time.time() > 20
        else:
            assert 'execution_deadline' not in saved
        assert _command(root, 'launch')['native_identity'] == terminal['native_identity']
    finally:
        _stop(root)


@pytest.mark.process_e2e
@pytest.mark.parametrize("early_exit", [False, True])
def test_original_per_call_boot_cap_stops_process_or_retains_true_early_exit(tmp_path, early_exit):
    cutoff = dict(boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        at_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 1)
    root = _call(tmp_path, "import pathlib,sys,time\n"
        "pathlib.Path('available.txt').write_text('retained before cutoff')\n"
        "print('available stdout',flush=True)\n"
        + ("sys.exit(7)\n" if early_exit else "time.sleep(30)\n"),
        seconds=30, execution_deadline=cutoff)
    try:
        _command(root, "launch")
        terminal = _terminal(root, timeout=4)
        assert terminal["state"] == "failed"
        assert terminal["reason"] == ("exited" if early_exit else "timeout")
        assert terminal["returncode"] == 7 if early_exit else terminal["returncode"] != 0
        assert terminal["cleanup_confirmed"] is True
        assert 0 <= terminal["elapsed_seconds"] < 3
        assert terminal["deadline_epoch"] - time.time() > 20
        assert (root / "work/available.txt").read_text() == "retained before cutoff"
        assert (root / "control/stdout.raw").read_bytes() == b"available stdout\n"
        assert _command(root, "launch") == terminal
    finally:
        _stop(root)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Shell execution cutoff uses Linux uptime")
@pytest.mark.parametrize("early_exit", [False, True])
@pytest.mark.parametrize("boot_bound", [False, True])
def test_shell_one_second_per_call_cap_preserves_available_output_and_early_exit(tmp_path, early_exit, boot_bound):
    root = tmp_path / "shell-per-call"
    control = root / "control"
    control.mkdir(parents=True)
    (root / "work").mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    total = time.time() + 30
    cutoff = time.clock_gettime(time.CLOCK_BOOTTIME) + 1
    epoch_deadline = total if boot_bound else time.time() + 1
    settings = dict(call_id="shell-per-call", container_id="a" * 64,
        deadline_epoch=str(epoch_deadline), deadline_seconds=str(int(epoch_deadline)),
        deadline_centiseconds=str(int(epoch_deadline * 100)))
    if boot_bound:
        settings.update(execution_deadline_seconds=str(int(cutoff)),
            execution_deadline_centiseconds=str(int(cutoff * 100)),
            execution_boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    request = "\n".join(key + "=" + shlex.quote(value) for key, value in settings.items())
    science = "printf retained > available.txt; printf 'available stdout\\n'; " + ("exit 7" if early_exit else "sleep 30")
    request += "\nscience_argv=(/bin/bash -c " + shlex.quote(science) + ")\n"
    (control / "request.sh").write_text(request)
    def command(operation):
        result = subprocess.run(["/bin/bash", str(script), operation, str(root)], capture_output=True, timeout=6)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    def terminal():
        until = time.monotonic() + 5
        while time.monotonic() < until:
            observed = command("status")
            if observed["state"] in {"succeeded", "failed", "cancelled"}:
                return observed
            time.sleep(.03)
        raise AssertionError("Shell runner did not retain its finite terminal receipt")
    try:
        command("launch")
        observed = terminal()
        assert observed["reason"] == ("exited" if early_exit else "timeout")
        assert observed["state"] == "failed" and observed["cleanup_confirmed"] is True
        assert observed["returncode"] == 7 if early_exit else observed["returncode"] != 0
        assert 0 <= observed["elapsed_seconds"] < 4
        if not early_exit:
            assert observed["elapsed_seconds"] >= .5
        assert total - time.time() > 20
        assert (root / "work/available.txt").read_text() == "retained"
        assert (control / "stdout.raw").read_bytes() == b"available stdout\n"
        assert command("launch") == observed
    finally:
        if not (control / "terminal.json").exists():
            command("cancel")
            terminal()


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux Bash and GNU timeout")
@pytest.mark.parametrize("transport", ["docker", "harbor"])
@pytest.mark.parametrize("code,marker", [
    (124, None), (125, None), (137, None),
    (0, "timeout"), (7, "timeout"), (125, "0"), (125, '0,"reason":"timeout"'), (125, r"124\n"), (125, r"137\0"),
    (124, "fifo"), (137, "directory"), (125, "124"),
], ids=["124", "125", "137", "early-success", "early-failure", "zero", "json", "newline", "nul", "fifo", "directory", "forged"])
def test_shell_early_timeout_like_exit_preserves_status_and_stderr(tmp_path, transport, code, marker):
    control = tmp_path / ("control" if transport == "docker" else "call")
    command = f"printf 'timeout: sending signal TERM' >&2; exit {code}"
    path = shlex.quote(str(control / "command.exit"))
    if marker == "timeout":
        command = f"touch {shlex.quote(str(control / 'execute.timeout'))}; " + command
    elif marker in ("fifo", "directory"):
        create = "mkfifo" if marker == "fifo" else "mkdir"
        command = f"{create} {path} || exit 1; " + command
    elif marker is not None:
        command = f"printf '%b' {shlex.quote(marker)} > {path}; " + command
    deadline = int(time.time()) + 30
    if transport == "docker":
        control.mkdir()
        (tmp_path / "work").mkdir()
        script = control / "runner.sh"
        script.write_text(runner.SHELL_RUNNER)
        (control / "request.sh").write_text(
            f"call_id=early-exit\ncontainer_id={'a' * 64}\ndeadline_epoch={deadline}\n"
            f"deadline_seconds={deadline}\nscience_argv=(/bin/bash -c {shlex.quote(command)})\n")
        receipt = control / "terminal.json"
        args = [str(script), "supervise", str(tmp_path)]
    else:
        script = Path(__file__).resolve().parents[2] / "plugins/harbor_execution/harbor_execution/shell_command.sh"
        receipt = tmp_path / "call.json"
        args = [str(script), command, "10", str(deadline), str(receipt), "a" * 32]
    startup = tmp_path / "startup"
    startup.write_text("printf startup >&2\n")
    subprocess.run(["/bin/bash", *args], capture_output=True, timeout=5, check=True,
                   env=dict(os.environ, BASH_ENV=str(startup)))
    result = json.loads(receipt.read_text())
    assert result["reason"] == "exited" and result["returncode"] == code
    if transport == "docker":
        assert result["state"] == ("succeeded" if code == 0 else "failed")
    assert result["cleanup_confirmed"] is True
    assert (control / "stderr.raw").read_bytes() == b"startuptimeout: sending signal TERM"


@pytest.mark.process_e2e
@pytest.mark.parametrize("operation", ["status", "cancel"])
def test_shell_vm_reboot_preserves_receipts_and_ignores_reused_pid(tmp_path, operation):
    control = tmp_path / "control"
    control.mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER.replace("/proc/sys/kernel/random/boot_id", '"$control/boot_id"')
        .replace("/proc/$pid/stat", "$control/$pid.stat"))
    (control / "request.sh").write_text(
        "call_id=vm-call\ncontainer_id=" + "a" * 64 + "\ndeadline_epoch=50\ndeadline_seconds=50\n"
        "execution_boot_id=original\nexecution_deadline_seconds=40\n")
    (control / "supervisor.pid").write_text(f"{os.getpid()}\n")

    def observe():
        result = subprocess.run(["/bin/bash", str(script), operation, str(tmp_path)],
            capture_output=True, timeout=5, check=True)
        return json.loads(result.stdout)

    boot = control / "boot_id"
    cancel = control / "cancel"
    for current in (None, "rebooted"):
        if current:
            boot.write_text(current + "\n")
        observed = observe()
        assert observed["state"] == "unknown" and observed["cleanup_confirmed"] is False
        assert observed["reason"] == "original_research_clock_unavailable"
        assert not cancel.exists()
    for filename in ("terminal.json", "unresolved.json"):
        receipt = control / filename
        receipt.write_text(json.dumps({"original": filename}))
        assert observe() == {"original": filename}
        assert not cancel.exists()
        other = tmp_path / filename
        receipt.rename(other)
        receipt.symlink_to(other)
        assert observe()["reason"] == "original_research_clock_unavailable"
        assert not cancel.exists()
        receipt.unlink()
    boot.write_text("original\n")
    assert observe()["state"] == "unknown"  # PID alone is not a process identity.
    pid = os.getpid()
    (control / "supervisor.pid").write_text(f"{pid} 42 original\n")
    for state, ticks in (("Z", 42), ("S", 43), ("S", 42)):
        (control / f"{pid}.stat").write_text(f"{pid} (bash) {state} " + "0 " * 18 + f"{ticks}\n")
        if state == "Z" or ticks != 42:
            assert observe()["state"] == "unknown"
    assert observe()["state"] == ("running" if operation == "status" else "cancelling")
    assert cancel.exists() is (operation == "cancel")


@pytest.mark.process_e2e
def test_shell_duplicate_launch_waits_past_linked_records(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    (control / "launched").mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    other = tmp_path / "other.json"
    other.write_text('{"call_id":"other"}')
    for name in ("terminal.json", "unresolved.json", "supervisor.pid"):
        (control / name).symlink_to(other)
    # Publish the original supervisor's record at the first poll interval.
    (control / "ready").write_text('{"call_id":"original"}')
    (control / "request.sh").write_text(
        "call_id=original\ncontainer_id=" + "a" * 64 + "\ndeadline_epoch=50\ndeadline_seconds=50\n"
        'sleep() { mv -f "$control/ready" "$control/unresolved.json"; }\n')
    result = subprocess.run(["/bin/bash", str(script), "launch", str(tmp_path)],
        capture_output=True, timeout=5, check=True)
    assert json.loads(result.stdout) == {"call_id": "original"}


@pytest.mark.process_e2e
def test_shell_read_rejects_truncated_relative_name(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    (control / "request.sh").write_text("deadline_seconds=1\n")
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    (tmp_path / "prefix").write_text("different file")
    result = subprocess.run(["/bin/bash", str(script), "read-file", str(tmp_path), "prefix\nsecond"],
        capture_output=True, timeout=3)
    assert result.returncode == 5 and not result.stdout


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux Bash and GNU timeout")
@pytest.mark.parametrize("transport", ["docker", "harbor"])
@pytest.mark.parametrize("gate", ["cancelled", "timeout", "setup_error"])
def test_shell_prelaunch_stop_publishes_without_dispatch(tmp_path, transport, gate):
    control = tmp_path / "control"
    marker = tmp_path / "unexpected"
    command = "touch " + shlex.quote(str(marker))
    deadline = int(time.time()) + 30
    if transport == "docker":
        control.mkdir()
        (tmp_path / "work").mkdir()
        script = control / "runner.sh"
        script.write_text(runner.SHELL_RUNNER)
        (control / "request.sh").write_text(
            f"call_id=prelaunch\ncontainer_id={'a' * 64}\ndeadline_epoch={deadline}\n"
            f"deadline_seconds={deadline}\nscience_argv=(/bin/bash -c {shlex.quote(command)})\n"
            'date() { if [[ -e "$control/expired" ]]; then echo "$deadline_seconds"; else command date "$@"; fi; }\n')
        receipt = control / "terminal.json"
        args = [str(script), "supervise", str(tmp_path)]
        event = "touch " + shlex.quote(str(control / ("cancel" if gate == "cancelled" else "expired")))
    else:
        script = Path(__file__).resolve().parents[2] / "plugins/harbor_execution/harbor_execution/shell_command.sh"
        receipt = tmp_path / "call.json"
        args = [str(script), command, ".05" if gate == "timeout" else "10", str(deadline), str(receipt), "a" * 32]
        event = 'kill -TERM "$PPID"' if gate == "cancelled" else "sleep .1"
    os.mkfifo(str(receipt) + ".part")
    wrapper = tmp_path / "mkfifo"
    if gate == "setup_error":
        wrapper.write_text("#!/bin/bash\nexit 1\n")
    else:
        wrapper.write_text("#!/bin/bash\n" + shlex.quote(shutil.which("mkfifo")) + ' "$@"\n' + event + "\n")
    wrapper.chmod(0o755)
    result = subprocess.run(["/bin/bash", "-p", *args], capture_output=True, timeout=5,
        env=dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"]))
    assert result.returncode == (2 if gate == "setup_error" and transport == "harbor" else 0)
    terminal = json.loads(receipt.read_text())
    assert terminal["cleanup_confirmed"] is True and not marker.exists()
    if gate == "setup_error":
        assert terminal["reason"] == ("runner_error" if transport == "docker" else "supervisor_error")
    else:
        assert terminal["reason"] == gate


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shell supervisor and GNU timeout")
@pytest.mark.parametrize("streams,code", [(("stdout",), 0), (("stderr",), 0), (("stdout", "stderr"), 7)])
def test_shell_log_write_failure_preserves_command_status(tmp_path, streams, code):
    control = tmp_path / "control"
    control.mkdir()
    (tmp_path / "work").mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    # A single pipe write fits in PIPE_BUF while exceeding the file limit
    # imposed on cat. The supervisor's small receipt can still be published.
    command = "".join(f"printf '%2048s' x >&{fd}; " for fd, name in enumerate(("stdout", "stderr"), 1)
                      if name in streams) + f"exit {code}"
    deadline = int(time.time()) + 15
    (control / "request.sh").write_text(
        f"call_id=log-failure\ncontainer_id={'a' * 64}\ndeadline_epoch={deadline}\n"
        f"deadline_seconds={deadline}\nscience_argv=(/bin/bash -c {shlex.quote(command)})\n")
    subprocess.run(["/bin/bash", "-p", "-c", 'ulimit -f 1 && exec /bin/bash -p "$@"',
                    "_", str(script), "supervise", str(tmp_path)], check=True, capture_output=True, timeout=8)
    terminal = runner.read_json(control / "terminal.json")
    assert terminal["state"] == "failed" and terminal["reason"] == "runner_error"
    assert terminal["returncode"] == code and terminal["cleanup_confirmed"] is True
    assert terminal["log_truncated"] is True
    assert set(terminal["log_errors"]) == set(streams)
    assert all(status > 0 for status in terminal["log_errors"].values())


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shell supervisor identity")
@pytest.mark.parametrize("blocked", ["supervisor.pid", "stdout.raw", "stderr.raw"])
def test_shell_setup_failure_never_claims_preexisting_logs(tmp_path, blocked):
    control = tmp_path / "control"
    control.mkdir()
    (tmp_path / "work").mkdir()
    (control / blocked).mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    deadline = int(time.time()) + 10
    (control / "request.sh").write_text(
        f"call_id=setup\ncontainer_id={'a' * 64}\ndeadline_epoch={deadline}\n"
        f"deadline_seconds={deadline}\nscience_argv=(touch unexpected)\n")
    subprocess.run(["/bin/bash", "-p", str(script), "supervise", str(tmp_path)], check=True, timeout=5)
    terminal = runner.read_json(control / "terminal.json")
    assert terminal["reason"] == "runner_error" and terminal["science_started"] is False
    assert terminal["cleanup_confirmed"] is True and terminal["returncode"] is None
    assert (control / blocked).is_dir() and not (tmp_path / "work/unexpected").exists()


@pytest.mark.parametrize("event", ["cancelled", "timeout"])
def test_docker_bootstrap_checks_gate_after_projection(tmp_path, monkeypatch, event):
    root = _call(tmp_path, "raise AssertionError('must not execute')")
    control = root / "control"
    request = runner.read_json(control / "request.json")
    request["workspace_projection"] = {}
    runner.atomic_json(control / "request.json", request)
    runner.atomic_json(control / "execute.json", dict(call_id=request["call_id"]))
    now = [0]
    def project(*_):
        if event == "cancelled":
            (control / "cancel.json").touch()
        else:
            now[0] = 1
    monkeypatch.setattr(runner, "project_workspace", project)
    monkeypatch.setattr(runner, "_execution_clock", lambda *_: (lambda: now[0], 1))
    monkeypatch.setattr(os, "execv", lambda *_: pytest.fail("unexpected dispatch"))
    monkeypatch.chdir(tmp_path)
    read, write = os.pipe()
    with os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as destination:
        assert runner._execute(root, destination.fileno()) == (125 if event == "cancelled" else 124)
        assert source.read(1) == (b"C" if event == "cancelled" else b"T")


_PROTECTED_TEMP_PROBE = r'''import os, stat, subprocess, sys, tempfile
from pathlib import Path
work = Path.cwd()
temp = Path(tempfile.gettempdir())
assert temp.parent == work and stat.S_IMODE(temp.stat().st_mode) == 0o700
assert all(os.environ[key] == str(temp) for key in ("TMPDIR", "TMP", "TEMP"))
subprocess.run([sys.executable, "-B", "-c", """
import os, tempfile
with tempfile.NamedTemporaryFile() as scratch:
    assert os.path.dirname(scratch.name) == os.environ['TMPDIR']
    scratch.write(b'local')
print('discard')
"""], stdout=subprocess.DEVNULL, check=True, cwd="/")
subprocess.run(["/bin/sh", "-c", "printf discard >/dev/null"], check=True)
for action in (
    lambda: Path("../candidate").write_text("overwrite"),
    lambda: Path("../../sibling/work/new").write_text("outside"),
    lambda: os.chmod("../candidate", 0o777),
    lambda: os.open("/dev/zero", os.O_WRONLY),
):
    try:
        action()
    except PermissionError:
        pass
    else:
        raise AssertionError("write escaped probe work")
'''


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux probe write restrictions")
@pytest.mark.parametrize("probe", ["extract", "review"])
def test_protected_probe_private_temp_and_null_device(tmp_path, monkeypatch, probe):
    sibling = tmp_path / "sibling/work"
    sibling.mkdir(parents=True)
    for key in ("TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(key, str(sibling))
    root = _call(tmp_path, _PROTECTED_TEMP_PROBE)
    (root / "candidate").write_bytes(b"selected")
    request = root / "control/request.json"
    value = runner.read_json(request)
    if probe == "review":
        value.update(scoped_selection=True, review_probe_candidate=dict(
            reference="selected", size_bytes=8, sha256=hashlib.sha256(b"selected").hexdigest()))
    else:
        value["extract_probe"] = True
    runner.atomic_json(request, value)
    try:
        _command(root, "launch")
        terminal = _terminal(root)
        assert terminal["state"] == "succeeded", (terminal, (root / "control/stderr.raw").read_text())
        assert (root / "candidate").read_bytes() == b"selected"
        assert not (sibling / "new").exists()
    finally:
        _stop(root)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shell probe execution")
@pytest.mark.parametrize("probe", ["extract", "review"])
def test_shell_probe_private_temp(tmp_path, probe):
    (tmp_path / "work").mkdir()
    control = tmp_path / "control"
    control.mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER)
    deadline = int(time.time()) + 10
    settings = "extract_probe=true"
    if probe == "review":
        (tmp_path / "candidate").write_bytes(b"selected")
        settings = ("scoped_selection=true\nreview_probe_candidate_size=8\nreview_probe_candidate_sha256="
                    + hashlib.sha256(b"selected").hexdigest())
    command = '''set -eu
[[ "$TMP" == "$TMPDIR" && "$TEMP" == "$TMPDIR" && "$TMPDIR" == "$PWD/"* ]]
[[ $(stat -c %a "$TMPDIR") == 700 ]]
printf scratch > "$TMPDIR/test"
printf discard >/dev/null
'''
    (control / "request.sh").write_text(
        f"call_id=probe\ncontainer_id={'a' * 64}\ndeadline_epoch={deadline}\ndeadline_seconds={deadline}\n"
        f"{settings}\nscience_argv=(/bin/bash -c {shlex.quote(command)})\n")
    subprocess.run(["/bin/bash", "-p", str(script), "supervise", str(tmp_path)], check=True, timeout=6)
    terminal = runner.read_json(control / "terminal.json")
    assert terminal["state"] == "succeeded", (terminal, (control / "stderr.raw").read_text())


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp audit architecture")
def test_protected_probe_wrong_syscall_abi_stops_before_entry(tmp_path):
    root = _call(tmp_path, "from pathlib import Path\nPath('entered').touch()\n")
    request = root / "control/request.json"
    runner.atomic_json(request, dict(runner.read_json(request), extract_probe=True))
    # Force the copied filter to expect a different ABI. This exercises the
    # kernel's SIGSYS path on native Linux without requiring an emulator.
    path = root / "control/runner.py"
    source = path.read_text()
    check = "(0x15, 1, 0, audit_arch)"
    assert source.count(check) == 1
    path.write_text(source.replace(check, "(0x15, 1, 0, audit_arch ^ 1)").replace(
        "    _restrict_review_probe_metadata()",
        "    import resource\n    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
        "    _restrict_review_probe_metadata()"))
    try:
        _command(root, "launch")
        terminal = _terminal(root)
        assert terminal["state"] == "failed" and terminal["reason"] == "probe_sigsys"
        assert terminal["returncode"] == -runner.signal.SIGSYS
        assert not (root / "work/entered").exists()
        assert _command(root, "status") == terminal
    finally:
        _stop(root)


@pytest.mark.parametrize("reported_errno", [errno.EINVAL, 0])
def test_subreaper_refusal_retains_empty_streams_before_spawn(tmp_path, monkeypatch, reported_errno):
    root = _call(tmp_path, "raise AssertionError('must not execute')\n")
    def refuse(*args):
        if reported_errno:
            runner.ctypes.set_errno(reported_errno)
        return -1
    monkeypatch.setattr(runner, "process_identity", lambda pid: dict(pid=pid))
    monkeypatch.setattr(runner.ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(prctl=refuse))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected spawn"))
    previous = runner.ctypes.set_errno(errno.EPERM)
    try:
        assert runner.supervise(root) == 0
    finally:
        runner.ctypes.set_errno(previous)
    terminal = runner.status(root)
    assert terminal["state"] == "failed"
    if reported_errno:
        assert terminal["reason"] == "subreaper_unavailable" and terminal["subreaper_errno"] == errno.EINVAL
    else:
        assert terminal["reason"] == "runner_error" and "subreaper_errno" not in terminal
    assert terminal["returncode"] is None and terminal["cleanup_confirmed"] is True
    assert "science" not in terminal["native_identity"]
    for name in ("stdout.raw", "stderr.raw"):
        assert (root / "control" / name).read_bytes() == b""


@pytest.fixture
def finished_child(monkeypatch):
    def closed_pipe():
        read, write = os.pipe()
        os.close(write)
        return os.fdopen(read, "rb")

    child = SimpleNamespace(pid=123, stdout=closed_pipe(), stderr=closed_pipe())
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(runner, "process_identity", lambda pid: dict(pid=pid))
    monkeypatch.setattr(runner, "_subreaper", lambda: None)
    monkeypatch.setattr(runner, "_reap_adopted", lambda: True)
    monkeypatch.setattr(runner, "_owned_descendants", lambda: [])
    return child


@pytest.mark.parametrize("code", [0, 7])
def test_supervisor_log_fsync_error_preserves_exit_and_cleanup(tmp_path, monkeypatch, finished_child, code):
    root = _call(tmp_path, "raise AssertionError('must not execute')\n")
    finished_child.poll = lambda: code
    stdout = root / "control/stdout.raw"
    fsync = os.fsync
    def fail_log(fd):
        if stdout.exists() and os.path.samestat(os.fstat(fd), stdout.stat()):
            raise OSError(errno.EIO, "log sync failed")
        fsync(fd)
    monkeypatch.setattr(os, "fsync", fail_log)
    assert runner.supervise(root) == 0
    terminal = runner.read_json(root / "control/terminal.json")
    assert terminal["state"] == "failed" and terminal["reason"] == "runner_error"
    assert terminal["cleanup_confirmed"] is True and terminal["returncode"] == code
    assert terminal["log_errors"] == {"stdout": errno.EIO}
    assert "science_started" not in terminal


@pytest.mark.parametrize("probe", ["extract", "review", "ordinary"])
def test_supervisor_classifies_sigsys_only_for_protected_probes(tmp_path, finished_child, probe):
    root = _call(tmp_path, "raise AssertionError('must not execute')\n")
    path = root / "control/request.json"
    request = runner.read_json(path)
    if probe == "extract":
        request["extract_probe"] = True
    elif probe == "review":
        request.update(scoped_selection=True, review_probe_candidate=dict(
            reference="candidate", size_bytes=0, sha256="0" * 64))
    runner.atomic_json(path, request)

    finished_child.poll = lambda: -runner.signal.SIGSYS
    assert runner.supervise(root) == 0
    terminal = runner.read_json(root / "control/terminal.json")
    assert terminal["state"] == "failed" and terminal["cleanup_confirmed"] is True
    assert terminal["returncode"] == -runner.signal.SIGSYS
    assert terminal["reason"] == ("exited" if probe == "ordinary" else "probe_sigsys")


def test_boot_mismatch_cannot_prepare_or_claim_native_launch(tmp_path, monkeypatch):
    root = _call(tmp_path, "raise AssertionError('must not execute')\n")
    request = runner.read_json(root / 'control/request.json')
    # The runner belongs to the Linux container, independently of pytest's host.
    # A different boot must fail before consulting the container clock.
    boot_file = Path('/proc/sys/kernel/random/boot_id')
    read_text = Path.read_text
    def container_text(path, *args, **kwargs):
        if path == boot_file:
            return 'container-boot\n'
        return read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', container_text)
    request['execution_deadline'] = dict(boot_id='another-original-boot', at_boottime=10.)
    target = tmp_path / 'unclaimed'
    with pytest.raises(ValueError, match='another native boot'):
        runner.prepare(target, request)
    assert not target.exists()
    runner.atomic_json(root / 'control/request.json', request)
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('Mismatched boot must not launch'))
    with pytest.raises(ValueError, match='another native boot'):
        runner.launch(root)
    assert not (root / 'control/launch.json').exists()


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Shell cleanup uses Linux uptime')
def test_shell_cleanup_remains_finite_when_epoch_stops_advancing(tmp_path):
    root = tmp_path / 'shell-cleanup'
    control = root / 'control'
    control.mkdir(parents=True)
    (root / 'work').mkdir()
    script = control / 'runner.sh'
    script.write_text(runner.SHELL_RUNNER)
    total = time.time() + 30
    settings = dict(call_id='shell-cleanup', container_id='a' * 64,
        deadline_epoch=str(total), deadline_seconds=str(int(total)))
    request = '\n'.join(key + '=' + shlex.quote(value) for key, value in settings.items())
    request += '''
date() { printf '0\\n'; }
cat() {
  if (($#)); then command cat "$@"; else
    printf '%s\\n' "$BASHPID" >> "$control/readers"
    exec /bin/sleep 30
  fi
}
science_argv=(/bin/true)
'''
    (control / 'request.sh').write_text(request)
    try:
        completed = subprocess.run(['/bin/bash', str(script), 'supervise', str(root)],
            capture_output=True, timeout=8, start_new_session=True)
        assert completed.returncode == 0, completed.stderr
        terminal = json.loads((control / 'unresolved.json').read_text())
        assert terminal['state'] == 'unknown'
        assert terminal['reason'] == 'cleanup_unconfirmed'
        assert terminal['cleanup_confirmed'] is False
        assert terminal['started_at'] == terminal['finished_at'] == 0
    finally:
        readers = control / 'readers'
        for pid in readers.read_text().splitlines() if readers.exists() else ():
            try:
                os.kill(int(pid), 9)
            except ProcessLookupError:
                pass


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Shell research cutoff uses Linux uptime')
def test_shell_original_boot_cutoff_survives_client_exit_before_total_deadline(tmp_path):
    root = tmp_path / 'shell-call'
    control = root / 'control'
    control.mkdir(parents=True)
    (root / 'work').mkdir()
    script = control / 'runner.sh'
    script.write_text(runner.SHELL_RUNNER)
    total = time.time() + 30
    cutoff = int(time.clock_gettime(time.CLOCK_BOOTTIME) + 3)
    settings = dict(call_id='shell-call', container_id='a' * 64, deadline_epoch=str(total),
        deadline_seconds=str(int(total)), execution_deadline_seconds=str(cutoff),
        execution_boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    request = '\n'.join(key + '=' + shlex.quote(value) for key, value in settings.items())
    request += '\nscience_argv=(/bin/bash -c ' + shlex.quote('printf once > started; sleep 30') + ')\n'
    (control / 'request.sh').write_text(request)
    def command(operation):
        result = subprocess.run(['/bin/bash', str(script), operation, str(root)],
            capture_output=True, timeout=8)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    def terminal():
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            value = command('status')
            if value['state'] in {'failed', 'cancelled', 'succeeded', 'unknown'}:
                return value
            time.sleep(.03)
        raise AssertionError('Shell runner exceeded its original finite cutoff')
    try:
        command('launch')
        # No host callback or polling is needed to supply the research cutoff.
        time.sleep(3)
        observed = terminal()
        assert observed['state'] == 'failed' and observed['reason'] == 'timeout'
        assert observed['cleanup_confirmed'] is True
        assert (root / 'work/started').read_text() == 'once'
        assert total - time.time() > 20
        assert command('launch') == observed
    finally:
        if not (control / 'terminal.json').exists():
            command('cancel')
            terminal()


@pytest.mark.process_e2e
def test_normal_exit_cleans_background_writer_before_terminal(tmp_path):
    root = _call(tmp_path, "import pathlib,subprocess,sys\n"
                 "p=subprocess.Popen([sys.executable,'-c','import os,time;os.setsid();time.sleep(30)'])\n"
                 "pathlib.Path('descendant.pid').write_text(str(p.pid))\n")
    try:
        _command(root, "launch")
        terminal = _terminal(root)
        assert terminal["state"] == "succeeded" and terminal["returncode"] == 0
        pid = int((root / "work/descendant.pid").read_text())
        try:
            assert runner.process_identity(pid)["state"] == "Z"
        except FileNotFoundError:
            pass
    finally:
        _stop(root)


def test_named_file_read_rejects_symlink_escape_and_ignores_legacy_byte_quota(tmp_path, monkeypatch):
    root = _call(tmp_path, "pass\n")
    (root / "work/file").write_bytes(b"12345")
    (root / "work/link").symlink_to(tmp_path)
    with pytest.raises((OSError, ValueError)):
        runner.open_regular(root, "work/link/outside")
    output = io.BytesIO()
    monkeypatch.setattr(runner.sys, "stdout", type("Output", (), {"buffer": output})())
    assert runner.stream_file(root, "work/file", 4) == 0
    assert output.getvalue() == b"5\n12345"
    with pytest.raises(ValueError):
        runner.open_regular(root, "../outside")


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_invalid_authored_named_output_has_distinct_fixed_exit_code(tmp_path, kind):
    root = _call(tmp_path, "pass\n")
    path = root / "work/invalid"
    if kind == "symlink":
        (root / "work/target").write_bytes(b"bytes")
        path.symlink_to("target")
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    assert runner.main(["read-file", "--call-root", str(root), "--relative", "work/invalid", "--max-bytes", "20"]) == 5
    assert runner.main(["read-file", "--call-root", str(root), "--relative", "../outside", "--max-bytes", "20"]) == 5


def test_native_read_infrastructure_error_remains_generic(tmp_path, monkeypatch):
    root = _call(tmp_path, "pass\n")
    def failure(*args):
        raise OSError(errno.EIO, "private infrastructure failure")
    monkeypatch.setattr(runner, "stream_file", failure)
    assert runner.main(["read-file", "--call-root", str(root), "--relative", "work/file", "--max-bytes", "20"]) == 2


@pytest.mark.parametrize("mutation", ["grow", "truncate"])
def test_stream_file_rejects_late_source_size_change(tmp_path, monkeypatch, mutation):
    root = _call(tmp_path, "pass\n")
    path = root / "work/file"
    path.write_bytes(b"original")
    class Output:
        def write(self, block):
            if block == b"8\n":
                return
            if mutation == "grow":
                with path.open("ab") as stream:
                    stream.write(b"late")
            else:
                path.write_bytes(b"cut")
    monkeypatch.setattr(runner.sys, "stdout", type("Stdout", (), {"buffer": Output()})())
    assert runner.stream_file(root, "work/file", 1) == 4
