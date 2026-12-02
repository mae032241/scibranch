"""Fake bounded subprocess transport; these tests need no Docker daemon."""
import json
import fcntl
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from harbor_execution import docker_backend as module


CONTAINER = "a" * 64


def _config(**changes):
    value = dict(container_id=CONTAINER, docker_argv=["docker", "--context", "bound-context"],
                 python_argv=["/usr/local/bin/python", "-B", "-u"], container_root="/tmp/original/calls",
                 max_seconds=30, max_log_bytes=4096, user="0:0", environment={"TASK_FLAG": "original"})
    value.update(changes)
    return value


def _state(**changes):
    value = dict(call_id="call-1", state="running", reason=None, returncode=None, started_at=1.,
                 finished_at=None, deadline_epoch=50., cleanup_confirmed=False,
                 native_identity={"container_id": CONTAINER, "supervisor": {"pid": 123, "start_ticks": 99}})
    value.update(changes)
    return value


class FakeTransport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append((command, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, dict):
            response = (0, json.dumps(response).encode(), b"")
        returncode, stdout, stderr = response
        if kwargs.get("sink"):
            kwargs["sink"](str(len(stdout)).encode() + b"\n")
            kwargs["sink"](stdout)
            stdout = b""
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_launch_uses_only_bound_id_preserves_exec_projection_and_exact_code_export(tmp_path, monkeypatch):
    code = tmp_path / "admitted-code"
    code.mkdir()
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
                               (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    assert backend.launch("call-1", code, "entry.py", ["--x", "1"], deadline_epoch=50.) == _state()
    commands = [command for command, _ in transport.commands]
    assert commands[0][-1] == CONTAINER and "inspect" in commands[0]
    copies = [command for command in commands if "cp" in command]
    assert copies[0][-2:] == [str(code) + "/.", CONTAINER + ":/tmp/original/calls/call-1/code"]
    assert copies[1][-1] == CONTAINER + ":/tmp/original/calls/call-1/control/runner.py"
    for command in commands:
        assert not any(item in command for item in ("run", "create", "rm", "remove", "compose", "pull"))
        if "exec" in command:
            assert command[command.index("--user") + 1] == "0:0"
            assert "TASK_FLAG=original" in command
            assert command[command.index(CONTAINER) + 1:command.index(CONTAINER) + 4] == ["/usr/local/bin/python", "-B", "-u"]
    request = json.loads(commands[1][-1])
    assert "scoped_selection" not in request
    assert request["deadline_epoch"] == 50.
    assert request["arguments"] == ["--x", "1"]
    assert all(kwargs["max_output_bytes"] == module.MAX_RESPONSE_BYTES for _, kwargs in transport.commands)


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("requested,research_seconds,expected", [(2, 20, 2), (20, 2, 2), (20, 20, 10)])
def test_launch_keeps_earliest_original_dispatch_host_and_research_cutoffs(
        tmp_path, monkeypatch, runner_mode, requested, research_seconds, expected):
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    native_now = [100.]
    monkeypatch.setattr(module.time, "time", lambda: 1000.)
    original_clock = time.clock_gettime
    monkeypatch.setattr(module.time, "clock_gettime",
        lambda selected: native_now[0] if selected == time.CLOCK_BOOTTIME else original_clock(selected))
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
        (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    config = _config(max_seconds=10, runner_mode=runner_mode,
        research_deadline=dict(boot_id=boot_id, at_boottime=100. + research_seconds),
        collection_deadline=dict(boot_id=boot_id, at_boottime=140.))
    backend = module.DockerBackend(config)
    dispatch_cutoff = dict(boot_id=boot_id, at_boottime=100. + min(requested, 10))
    # Time spent between admission and native preparation consumes this call's
    # original allowance. The backend must not grant another relative timeout.
    native_now[0] += .5
    backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=1000. + requested,
        execution_deadline=dispatch_cutoff)
    prepare_command = transport.commands[1][0]
    request = next(json.loads(part) for part in prepare_command if part.startswith('{"call_id":'))
    assert request["execution_deadline"] == dict(boot_id=boot_id, at_boottime=100. + expected)
    assert config["max_seconds"] == backend.config["max_seconds"] == 10
    if runner_mode == "shell":
        settings = prepare_command[-2]
        assert "execution_deadline_centiseconds=" + str((100 + expected) * 100) in settings
        assert "deadline_centiseconds=" + str(int(request["deadline_epoch"] * 100)) in settings


def test_duplicate_transfer_claim_never_copies_or_launches_again(tmp_path, monkeypatch):
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": False},
                               {"Id": CONTAINER, "State": {"Running": True}}, {"runner_present": True}, _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    assert backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50.) == _state()
    assert not any("cp" in command for command, _ in transport.commands)
    assert transport.commands[-1][0][-3:] == ["status", "--call-root", "/tmp/original/calls/call-1"]


def test_status_missing_native_marker_and_stopped_original_remain_unknown(monkeypatch):
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"runner_present": False},
                               {"Id": CONTAINER, "State": {"Running": False}}])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    missing = backend.state("call-1")
    assert missing["state"] == "unknown" and missing["cleanup_confirmed"] is False
    stopped = backend.cancel("call-1")
    assert stopped["state"] == "unknown" and stopped["returncode"] is None
    assert stopped["cleanup_confirmed"] is True
    assert not any("cancel" in command for command, _ in transport.commands)


def test_cancel_uses_original_call_and_not_host_client_pid(monkeypatch):
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"runner_present": True},
                               _state(), _state(state="cancelling")])
    monkeypatch.setattr(module, "run_bounded", transport)
    assert module.DockerBackend(_config()).cancel("call-1")["state"] == "cancelling"
    assert transport.commands[-1][0][-3:] == ["cancel", "--call-root", "/tmp/original/calls/call-1"]


def test_named_read_streams_once_to_exclusive_file_with_no_partial_on_failure(tmp_path, monkeypatch):
    running = {"Id": CONTAINER, "State": {"Running": True}}
    transport = FakeTransport([running, (0, b"original bytes", b""), running,
                               (3, b"partial", b"missing private path"), running, (4, b"", b"too large")])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    retained = tmp_path / "retained"
    backend.read_file("call-1", "work/artifacts/result.json", retained, max_bytes=20, timeout_seconds=1.)
    assert retained.read_bytes() == b"original bytes"
    assert stat.S_IMODE(retained.stat().st_mode) == 0o400
    assert not retained.with_name(retained.name + ".harbor-part").exists()
    with pytest.raises(FileExistsError):
        backend.read_file("call-1", "work/artifacts/result.json", retained, max_bytes=20, timeout_seconds=1.)
    with pytest.raises(module.FileMissing):
        backend.read_file("call-1", "control/stdout.raw", tmp_path / "missing", max_bytes=20, timeout_seconds=1.)
    assert not (tmp_path / "missing").exists()
    with pytest.raises(module.FileChanged):
        backend.read_file("call-1", "work/artifacts/large", tmp_path / "large", max_bytes=20, timeout_seconds=1.)
    assert not (tmp_path / "large").exists()


def test_read_ignores_legacy_byte_quota_and_removes_interrupted_partial(tmp_path, monkeypatch):
    running = {"Id": CONTAINER, "State": {"Running": True}}
    transport = FakeTransport([running, (0, b"too many bytes", b""), running, TimeoutError("private Docker endpoint")])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    destination = tmp_path / "complete"
    backend.read_file("call-1", "work/output", destination, max_bytes=3, timeout_seconds=1.)
    assert destination.read_bytes() == b"too many bytes"
    assert "--max-bytes" not in transport.commands[1][0]
    with pytest.raises(module.BackendError) as caught:
        backend.read_file("call-1", "work/output", tmp_path / "interrupted", max_bytes=3, timeout_seconds=1.)
    assert caught.value.facts["error_type"] == "TimeoutError"
    assert not (tmp_path / "interrupted").exists()


def test_retry_cleans_only_named_part_and_never_publishes_while_streaming(tmp_path, monkeypatch):
    retained = tmp_path / "retained"
    partial = tmp_path / "retained.harbor-part"
    partial.write_bytes(b"abandoned bytes")
    def transport(command, **kwargs):
        assert not retained.exists()
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        kwargs["sink"](b"14\ncomplete bytes")
        assert not retained.exists()
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(module, "run_bounded", transport)
    module.DockerBackend(_config()).read_file("call-1", "work/output", retained, max_bytes=20, timeout_seconds=1.)
    assert retained.read_bytes() == b"complete bytes"
    assert not partial.exists()


def test_file_read_shares_the_explicit_budget_between_inspect_and_stream(tmp_path, monkeypatch):
    clock = [100.]
    calls = []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    def transport(command, **kwargs):
        calls.append((command, kwargs))
        if "inspect" in command:
            clock[0] += .6
            return SimpleNamespace(returncode=0, stdout=json.dumps({"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        kwargs["sink"](b"8\ncomplete")
        clock[0] += .3
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(module, "run_bounded", transport)
    destination = tmp_path / "retained"
    module.DockerBackend(_config()).read_file("call-1", "work/output", destination, max_bytes=20, timeout_seconds=1.)
    assert destination.read_bytes() == b"complete"
    assert calls[0][1]["context"] is calls[1][1]["context"]
    assert calls[0][1]["timeout"] == pytest.approx(1.)
    assert calls[1][1]["timeout"] == pytest.approx(.4)
    assert calls[0][1]["context"].deadline_monotonic == 101.


@pytest.mark.parametrize("slow_phase", ["inspect", "stream"])
def test_file_read_budget_expiry_never_publishes_a_final(tmp_path, monkeypatch, slow_phase):
    clock = [100.]
    calls = []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    def transport(command, **kwargs):
        calls.append(command)
        if "inspect" in command:
            clock[0] += 1.1 if slow_phase == "inspect" else .4
            return SimpleNamespace(returncode=0, stdout=json.dumps({"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        kwargs["sink"](b"7\npartial")
        clock[0] += .7
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(module, "run_bounded", transport)
    destination = tmp_path / "retained"
    with pytest.raises(module.BackendError) as caught:
        module.DockerBackend(_config()).read_file("call-1", "work/output", destination, max_bytes=20, timeout_seconds=1.)
    assert caught.value.facts["error_type"] == "TimeoutError"
    assert len(calls) == (1 if slow_phase == "inspect" else 2)
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".harbor-part").exists()


def test_invalid_named_file_is_typed_and_transport_failure_remains_uncertain(tmp_path, monkeypatch):
    running = {"Id": CONTAINER, "State": {"Running": True}}
    transport = FakeTransport([running, (5, b"", b""), running, (2, b"", b"private infrastructure failure")])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    with pytest.raises(module.FileInvalid):
        backend.read_file("call-1", "work/artifacts/invalid", tmp_path / "invalid", max_bytes=20, timeout_seconds=1.)
    with pytest.raises(module.BackendError) as caught:
        backend.read_file("call-1", "work/artifacts/failure", tmp_path / "failed", max_bytes=20, timeout_seconds=1.)
    assert not isinstance(caught.value, (module.FileInvalid, module.FileMissing, module.FileTooLarge))
    assert not (tmp_path / "invalid").exists() and not (tmp_path / "failed").exists()


def test_binding_mismatch_private_transport_error_and_path_escape_fail_closed(tmp_path, monkeypatch):
    transport = FakeTransport([{"Id": "b" * 64, "State": {"Running": True}}])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config())
    with pytest.raises(module.BackendError):
        backend.state("call-1")
    with pytest.raises(ValueError):
        backend.read_file("../different", "work/file", tmp_path / "x", max_bytes=1, timeout_seconds=1.)
    with pytest.raises(ValueError):
        backend.read_file("call-1", "../different", tmp_path / "x", max_bytes=1, timeout_seconds=1.)
    with pytest.raises(ValueError):
        module.DockerBackend(_config(container_id="short"))
    with pytest.raises(ValueError):
        module.DockerBackend(_config(container_root="/app/scratch"))


def test_nonroot_config_or_original_container_user_rejected_before_upload(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="only the original root effective user"):
        module.DockerBackend(_config(user="1000:1000"))
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}, "Config": {"User": "scientist"}}])
    monkeypatch.setattr(module, "run_bounded", transport)
    with pytest.raises(module.UnsupportedUser, match="only the original root effective user"):
        module.DockerBackend(_config(user=None)).launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50.)
    assert len(transport.commands) == 1 and "inspect" in transport.commands[0][0]


def test_chunked_read_keeps_complete_original_above_legacy_limit(tmp_path, monkeypatch):
    blocks = [b"first", b"second", b"last"]
    def transport(command, **kwargs):
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        assert kwargs["sink"] is not None
        kwargs["sink"](b"1")
        kwargs["sink"](b"5\n")
        for block in blocks:
            kwargs["sink"](block)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(module, "run_bounded", transport)
    destination = tmp_path / "original"
    module.DockerBackend(_config(max_log_bytes=1)).read_file(
        "call-1", "control/stdout.raw", destination, max_bytes=1, timeout_seconds=1.)
    assert destination.read_bytes() == b"".join(blocks)


@pytest.mark.parametrize("declared,payload", [(9, b"short"), (2, b"long")])
def test_exact_source_size_mismatch_never_publishes_a_final(tmp_path, monkeypatch, declared, payload):
    def transport(command, **kwargs):
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        kwargs["sink"](str(declared).encode() + b"\n")
        kwargs["sink"](payload)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(module, "run_bounded", transport)
    destination = tmp_path / "original"
    with pytest.raises(module.FileChanged):
        module.DockerBackend(_config()).read_file(
            "call-1", "work/artifacts/result.json", destination, timeout_seconds=1.)
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".harbor-part").exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("payload", [b"", b"complete old-call original\n"])
def test_readonly_transfer_collects_old_frozen_call_without_upgrading_or_relaunching(
        tmp_path, monkeypatch, runner_mode, payload):
    root = tmp_path / "calls/call-1"
    control = root / "control"
    control.mkdir(parents=True)
    legacy = control / ("runner.py" if runner_mode == "python" else "runner.sh")
    # A historical supervisor can require --max-bytes and emit unframed bytes.
    # Collection must never invoke or replace it.
    frozen = (b"raise AssertionError('old runner must not be invoked; --max-bytes raw protocol')\n"
              if runner_mode == "python" else b"exit 99 # historical raw read-file protocol\n")
    legacy.write_bytes(frozen)
    (control / "stdout.raw").write_bytes(payload)
    commands = []
    def transport(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        assert "cp" not in command and "launch" not in command
        assert str(legacy) not in command
        argv = command[command.index(CONTAINER) + 1:]
        result = subprocess.run(argv, capture_output=True, timeout=2)
        for offset in range(0, len(result.stdout), 3):
            kwargs["sink"](result.stdout[offset:offset + 3])
        return SimpleNamespace(returncode=result.returncode, stdout=b"", stderr=result.stderr)
    monkeypatch.setattr(module, "run_bounded", transport)
    destination = tmp_path / "retained"
    module.DockerBackend(_config(container_root=str(tmp_path / "calls"),
        python_argv=[sys.executable, "-B", "-u"], runner_mode=runner_mode)).read_file(
        "call-1", "control/stdout.raw", destination, timeout_seconds=3.)
    assert destination.read_bytes() == payload
    assert legacy.read_bytes() == frozen
    assert len(commands) == 2


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
def test_scoped_selection_is_frozen_in_native_request_without_changing_normal_requests(
        tmp_path, monkeypatch, runner_mode):
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
        (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    module.DockerBackend(_config(runner_mode=runner_mode)).launch(
        "call-1", tmp_path, "entry.py", [], deadline_epoch=50., scoped_selection=True)
    command = transport.commands[1][0]
    request = next(json.loads(part) for part in command if part.startswith('{"call_id":'))
    assert request["scoped_selection"] is True
    if runner_mode == "shell":
        assert "scoped_selection=true" in command[-1]


def _native_queue_call(tmp_path, runner_mode, *, scoped=True, seconds=8., environment=None):
    """Use the shipped supervisor directly; no Docker daemon or client fake."""
    from docker_execution import runner
    root = tmp_path / "call-1"
    marker = tmp_path / "scientist-started"
    deadline = time.time() + seconds
    request = dict(call_id="call-1", container_id=CONTAINER, entry="entry.py",
        arguments=[str(marker)], python_argv=[sys.executable], deadline_epoch=deadline)
    if scoped:
        request["scoped_selection"] = True
    assert runner.prepare(root, request)
    (root / "code/entry.py").write_text(
        "from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text('started')\n")
    if runner_mode == "python":
        command = [sys.executable, str(Path(runner.__file__)), "OPERATION", "--call-root", str(root)]
    else:
        script = root / "control/runner.sh"
        script.write_text(runner.SHELL_RUNNER)
        science = [sys.executable, str(root / "code/entry.py"), str(marker)]
        (root / "control/request.sh").write_text(
            "call_id=call-1\ncontainer_id=" + CONTAINER + "\n"
            "deadline_epoch=" + str(deadline) + "\ndeadline_seconds=" + str(int(deadline)) + "\n"
            "deadline_centiseconds=" + str(int(deadline * 100)) + "\n"
            "scoped_selection=" + ("true" if scoped else "false") + "\n"
            "science_argv=(" + shlex.join(science) + ")\n")
        command = ["/bin/bash", str(script), "OPERATION", str(root)]
    def invoke(operation):
        argv = [operation if part == "OPERATION" else part for part in command]
        completed = subprocess.run(argv, capture_output=True, timeout=4, env=environment)
        assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        return json.loads(completed.stdout)
    return invoke, root, marker, request


def _native_terminal(invoke):
    until = time.monotonic() + 6.
    while time.monotonic() < until:
        state = invoke("status")
        if state["state"] in {"succeeded", "failed", "cancelled", "unknown"}:
            return state
        time.sleep(.03)
    pytest.fail("native supervisor did not finish its original bounded call")


@pytest.mark.process_e2e
@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("outcome", ["released", "cancelled", "timeout"])
def test_scoped_native_queue_waits_cancels_or_expires_without_starting_twice(
        tmp_path, runner_mode, outcome):
    if runner_mode == "shell" and shutil.which("flock") is None:
        pytest.skip("native shell advisory lock is unavailable")
    invoke, root, marker, request = _native_queue_call(
        tmp_path, runner_mode, seconds=1.2 if outcome == "timeout" else 8.)
    with (tmp_path / ".execution.lock").open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_SH)
        try:
            first = invoke("launch")
            assert first["state"] == "running"
            assert not marker.exists()
            identity = (root / ("control/identity.json" if runner_mode == "python"
                                else "control/supervisor.pid")).read_bytes()
            assert invoke("launch")["state"] == "running"
            assert (root / ("control/identity.json" if runner_mode == "python"
                            else "control/supervisor.pid")).read_bytes() == identity
            assert invoke("status")["state"] == "running"
            assert not marker.exists()
            if outcome == "released":
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            elif outcome == "cancelled":
                invoke("cancel")
            terminal = _native_terminal(invoke)
        finally:
            # A failed assertion must still stop this exact finite supervisor.
            invoke("cancel")
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert terminal["cleanup_confirmed"] is True
    assert terminal["deadline_epoch"] == request["deadline_epoch"]
    assert terminal["state"] == ("succeeded" if outcome == "released" else
                                 "cancelled" if outcome == "cancelled" else "failed")
    assert terminal["reason"] == ("exited" if outcome == "released" else outcome)
    assert marker.exists() is (outcome == "released")
    assert invoke("launch") == terminal


@pytest.mark.process_e2e
@pytest.mark.parametrize("runner_mode", ["python", "shell"])
def test_normal_native_runs_retain_shared_concurrency(tmp_path, runner_mode):
    invoke, _, marker, _ = _native_queue_call(tmp_path, runner_mode, scoped=False)
    with (tmp_path / ".execution.lock").open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_SH)
        invoke("launch")
        try:
            assert _native_terminal(invoke)["state"] == "succeeded"
        finally:
            invoke("cancel")
    assert marker.exists()


def _wait_native_condition(predicate, description, *, seconds=2.):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(.01)
    pytest.fail(description)


def _native_process_identity(pid):
    from docker_execution import runner
    try:
        return runner.process_identity(pid)
    except (OSError, ValueError, IndexError):
        return None


def _native_process_state(pid):
    identity = _native_process_identity(pid)
    return None if identity is None else identity["state"]


def _native_lock_available(path, mode):
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def _start_shell_supervisor(root):
    if shutil.which("flock") is None:
        pytest.skip("native shell advisory lock is unavailable")
    return subprocess.Popen(["/bin/bash", str(root / "control/runner.sh"), "supervise", str(root)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def _cleanup_shell_fixture(supervisor, science_group=None):
    # These are only the sessions/groups created by this test. Never enumerate
    # or signal other same-user processes, including other test supervisors.
    for group in (science_group, supervisor.pid):
        if group is not None:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
    supervisor.wait(timeout=2.)


@pytest.mark.process_e2e
def test_ordinary_shell_call_waits_for_exclusive_slot_before_science(tmp_path):
    _, root, marker, _ = _native_queue_call(tmp_path, "shell", scoped=False)
    with (tmp_path / ".execution.lock").open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        supervisor = _start_shell_supervisor(root)
        try:
            _wait_native_condition(lambda: (root / "control/supervisor.pid").exists(),
                "original shell supervisor did not start")
            time.sleep(.12)
            assert supervisor.poll() is None
            assert not marker.exists()
            assert not (root / "control/stdout.pipe").exists()
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            assert supervisor.wait(timeout=4.) == 0
            terminal = json.loads((root / "control/terminal.json").read_text())
            assert terminal["state"] == "succeeded"
            assert terminal["cleanup_confirmed"] is True
            assert marker.exists()
        finally:
            _cleanup_shell_fixture(supervisor)


@pytest.mark.process_e2e
@pytest.mark.parametrize("cancelled", [False, True])
def test_shell_slot_cancellation_precedes_an_already_expired_deadline(tmp_path, cancelled):
    _, root, marker, _ = _native_queue_call(tmp_path, "shell", seconds=-1.)
    if cancelled:
        (root / "control/cancel").touch()
    supervisor = _start_shell_supervisor(root)
    try:
        assert supervisor.wait(timeout=2.) == 0
        terminal = json.loads((root / "control/terminal.json").read_text())
        assert terminal["state"] == ("cancelled" if cancelled else "failed")
        assert terminal["reason"] == ("cancelled" if cancelled else "timeout")
        assert terminal["returncode"] == (None if cancelled else 124)
        assert terminal["cleanup_confirmed"] is True
        assert not marker.exists()
        assert not (root / "control/stdout.pipe").exists()
    finally:
        _cleanup_shell_fixture(supervisor)


@pytest.mark.process_e2e
def test_shell_fifo_readers_cannot_retain_slot_before_science_after_supervisor_kill(tmp_path):
    _, root, marker, _ = _native_queue_call(tmp_path, "shell")
    script = root / "control/runner.sh"
    original = script.read_text()
    launch = "      setsid timeout --signal=TERM"
    assert original.count(launch) == 1
    # Freeze only the supervisor after both readers are forked and before any
    # scientific FIFO writer exists. Reader children must run their redirections.
    script.write_text(original.replace(launch,
        "      printf '%s %s\\n' \"$out_reader\" \"$err_reader\" > \"$control/readers.checkpoint.part\"\n"
        "      mv \"$control/readers.checkpoint.part\" \"$control/readers.checkpoint\"\n"
        "      kill -STOP \"$$\"\n" + launch))
    supervisor = _start_shell_supervisor(root)
    try:
        checkpoint = root / "control/readers.checkpoint"
        _wait_native_condition(checkpoint.exists, "shell did not reach the pre-science checkpoint")
        readers = [int(value) for value in checkpoint.read_text().split()]
        assert len(readers) == 2
        _wait_native_condition(lambda: _native_process_state(supervisor.pid) == "T"
            and all(_native_process_state(pid) == "S" for pid in readers),
            "supervisor or FIFO readers did not reach the controlled checkpoint")
        assert all(_native_process_identity(pid)["pgid"] == supervisor.pid for pid in readers)
        assert not marker.exists()
        assert not _native_lock_available(tmp_path / ".execution.lock", fcntl.LOCK_SH)
        supervisor.kill()
        supervisor.wait(timeout=2.)
        _wait_native_condition(
            lambda: _native_lock_available(tmp_path / ".execution.lock", fcntl.LOCK_EX),
            "FIFO readers retained the scientific slot after supervisor loss")
        assert all(_native_process_state(pid) == "S" for pid in readers)
        assert all(not Path(f"/proc/{pid}/fd/9").exists() for pid in readers)
        assert _native_lock_available(tmp_path / ".execution.lock", fcntl.LOCK_SH)
        assert _native_lock_available(tmp_path / ".execution.lock", fcntl.LOCK_EX)
        assert not marker.exists()
    finally:
        _cleanup_shell_fixture(supervisor)


@pytest.mark.process_e2e
def test_original_shell_science_retains_slot_after_supervisor_sigkill(tmp_path):
    _, root, marker, _ = _native_queue_call(tmp_path, "shell")
    (root / "code/entry.py").write_text(
        "from pathlib import Path\nimport json, os, sys, time\n"
        "target = Path(sys.argv[1])\n"
        "partial = target.with_suffix('.part')\n"
        "partial.write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}))\n"
        "partial.replace(target)\n"
        "time.sleep(6)\n")
    supervisor = _start_shell_supervisor(root)
    science_group = None
    try:
        _wait_native_condition(marker.exists, "original scientific command did not start")
        scientific = json.loads(marker.read_text())
        science_group = scientific["pgid"]
        assert science_group != supervisor.pid
        assert scientific["pid"] != science_group
        identity = _native_process_identity(scientific["pid"])
        assert identity is not None and identity["pgid"] == science_group
        supervisor.kill()
        supervisor.wait(timeout=2.)
        # Kill only the timeout leader to isolate the original scientific
        # process's descriptor ownership from its remaining native watchdog.
        os.kill(science_group, signal.SIGKILL)
        _wait_native_condition(lambda: _native_process_state(science_group) in {None, "Z"},
            "original timeout leader did not stop")
        assert _native_process_state(scientific["pid"]) not in {None, "Z"}
        lock = tmp_path / ".execution.lock"
        assert os.stat(f"/proc/{scientific['pid']}/fd/9").st_ino == lock.stat().st_ino
        assert not _native_lock_available(lock, fcntl.LOCK_SH)
        assert not _native_lock_available(lock, fcntl.LOCK_EX)
        os.killpg(science_group, signal.SIGKILL)
        _wait_native_condition(lambda: _native_lock_available(lock, fcntl.LOCK_EX),
            "scientific slot was not released after the original command stopped")
    finally:
        _cleanup_shell_fixture(supervisor, science_group)


@pytest.mark.process_e2e
@pytest.mark.parametrize("scoped", [False, True])
def test_shell_without_flock_keeps_normal_jobs_and_rejects_scoped_before_science(tmp_path, scoped):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("date", "mv", "mkdir", "cat", "setsid", "sleep", "timeout", "mkfifo", "rm"):
        original = shutil.which(name)
        assert original is not None
        (tools / name).symlink_to(original)
    environment = dict(os.environ, PATH=str(tools))
    invoke, _, marker, _ = _native_queue_call(tmp_path, "shell", scoped=scoped, environment=environment)
    invoke("launch")
    try:
        terminal = _native_terminal(invoke)
    finally:
        invoke("cancel")
    assert terminal["cleanup_confirmed"] is True
    assert terminal["state"] == ("failed" if scoped else "succeeded")
    assert terminal["reason"] == ("serialization_unavailable" if scoped else "exited")
    assert marker.exists() is not scoped


@pytest.mark.parametrize("marker", [None, 0, 1, "true", [], {}])
def test_docker_accepted_debug_probe_rejects_non_boolean_markers(marker):
    from docker_execution import experiments
    execution = object.__new__(experiments.DockerExecution)
    execution.config = {"scope": "scope"}
    execution.frozen_interface = None
    accepted = dict(scope="scope", config_record=execution.config, debug_probe=marker)
    with pytest.raises(experiments.e.IntegrityError, match="debug probe marker changed"):
        execution._check_accepted(accepted, None)


@pytest.mark.parametrize("marked,marker", [(False, None), (True, False), (True, True)])
def test_docker_accepted_debug_probe_preserves_boolean_and_legacy_records(marked, marker):
    from docker_execution import experiments
    execution = object.__new__(experiments.DockerExecution)
    execution.config = {"scope": "scope"}
    execution.frozen_interface = None
    accepted = dict(scope="scope", config_record=execution.config)
    if marked:
        accepted["debug_probe"] = marker
    original = dict(accepted)
    assert execution._check_accepted(accepted, None) is accepted
    assert accepted == original
    assert ("debug_probe" in accepted) is marked


def test_debug_probe_collects_logs_without_harvesting_scientific_result(tmp_path, monkeypatch):
    from docker_execution import experiments
    execution = object.__new__(experiments.DockerExecution)
    execution.config = {"collection_seconds": 10, "max_seconds": 60}
    published = {}
    execution.records = SimpleNamespace(config={}, directory=lambda _: tmp_path,
        publish=lambda _, name, value: published.update({name: value}))
    for name in ("accepted.json", "docker-dispatch.json", "terminal.json"):
        (tmp_path / name).write_text("{}")
    transfers = []
    def transfer(accepted, relative, destination, *rest):
        transfers.append(relative)
        assert relative in {"control/stdout.raw", "control/stderr.raw"}
        destination.write_text("debug observation")
        return experiments.e.proof(destination)
    execution._transfer = transfer
    monkeypatch.setattr(experiments, "artifact_directory",
        lambda *args: pytest.fail("debug probe must not create or collect scientific artifacts"))
    accepted = dict(call_id="call-1", scope="scope", parent={}, debug_probe=True,
        result_declaration={"version": 1, "metrics": [{"name": "forbidden", "value": 1}]})
    completed = execution._completion(accepted, _state(state="succeeded", returncode=0,
        cleanup_confirmed=True))
    assert transfers == ["control/stdout.raw", "control/stderr.raw"]
    assert completed["outputs"] == []
    assert completed["result"] == dict(status="debug_probe", metrics=[], outputs=[])
    assert len(published["collected.json"]["outputs"]) == 2
