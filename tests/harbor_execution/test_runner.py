"""Real finite runner processes; no Docker daemon or external packages."""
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
    (125, "0"), (125, '0,"reason":"timeout"'), (125, r"124\n"), (125, r"137\0"),
    (124, "fifo"), (137, "directory"), (125, "124"),
], ids=["124", "125", "137", "zero", "json", "newline", "nul", "fifo", "directory", "forged"])
def test_shell_early_timeout_like_exit_preserves_status_and_stderr(tmp_path, transport, code, marker):
    control = tmp_path / ("control" if transport == "docker" else "call")
    command = f"printf 'timeout: sending signal TERM' >&2; exit {code}"
    path = shlex.quote(str(control / "command.exit"))
    if marker in ("fifo", "directory"):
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
        assert result["state"] == "failed"
    assert result["cleanup_confirmed"] is True
    assert (control / "stderr.raw").read_bytes() == b"startuptimeout: sending signal TERM"


@pytest.mark.process_e2e
@pytest.mark.parametrize("operation", ["status", "cancel"])
def test_shell_vm_reboot_preserves_receipts_and_ignores_reused_pid(tmp_path, operation):
    control = tmp_path / "control"
    control.mkdir()
    script = control / "runner.sh"
    script.write_text(runner.SHELL_RUNNER.replace("/proc/sys/kernel/random/boot_id", '"$control/boot_id"'))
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
        receipt.unlink()
    boot.write_text("original\n")
    assert observe()["state"] == ("running" if operation == "status" else "cancelling")
    assert cancel.exists() is (operation == "cancel")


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


@pytest.mark.parametrize("probe", ["extract", "review", "ordinary"])
def test_supervisor_classifies_sigsys_only_for_protected_probes(tmp_path, monkeypatch, probe):
    root = _call(tmp_path, "raise AssertionError('must not execute')\n")
    path = root / "control/request.json"
    request = runner.read_json(path)
    if probe == "extract":
        request["extract_probe"] = True
    elif probe == "review":
        request.update(scoped_selection=True, review_probe_candidate=dict(
            reference="candidate", size_bytes=0, sha256="0" * 64))
    runner.atomic_json(path, request)

    def closed_pipe():
        read, write = os.pipe()
        os.close(write)
        return os.fdopen(read, "rb")

    child = SimpleNamespace(pid=123, stdout=closed_pipe(), stderr=closed_pipe(),
        poll=lambda: -runner.signal.SIGSYS)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(runner, "process_identity", lambda pid: dict(pid=pid))
    monkeypatch.setattr(runner, "_subreaper", lambda: None)
    monkeypatch.setattr(runner, "_reap_adopted", lambda: True)
    monkeypatch.setattr(runner, "_owned_descendants", lambda: [])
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
