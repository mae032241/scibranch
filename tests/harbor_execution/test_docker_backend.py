"""Fake bounded subprocess transport; these tests need no Docker daemon."""
import json
import fcntl
import hashlib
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

from scidiscovery.research_loop import host_clock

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
    assert "workspace_projection" not in request
    assert request["deadline_epoch"] == 50.
    assert request["arguments"] == ["--x", "1"]
    assert all(kwargs["max_output_bytes"] == module.MAX_RESPONSE_BYTES for _, kwargs in transport.commands)


@pytest.mark.parametrize("mode", ["shell", "python"])
def test_launch_preserves_newline_in_exact_entry_argv(tmp_path, monkeypatch, mode):
    from docker_execution import runner
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
                               (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(runner_mode=mode))
    entry = "prefix\nsuffix.py"
    (tmp_path / entry).write_text("pass")
    assert backend.launch("call-1", tmp_path, entry, [], deadline_epoch=time.time() + 10) == _state()
    command = transport.commands[1][0]
    request = json.loads(command[-2] if mode == "shell" else command[-1])
    runner.validate_request(request)
    assert request["entry"] == entry
    if mode == "shell":
        argv = shlex.split(command[-1].partition("science_argv=(")[2].strip()[:-1])
        assert argv[-1] == "/tmp/original/calls/call-1/code/" + entry


def test_launch_scoped_code_selection_propagates_json_and_shell_exclusive_flags(tmp_path, monkeypatch):
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
                               (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(runner_mode="shell"))
    assert backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50.,
        scoped_selection=True) == _state()
    command = transport.commands[1][0]
    request = json.loads(command[-2])
    assert request["scoped_selection"] is True
    assert "review_probe_candidate" not in request
    assert "scoped_selection=true" in command[-1].splitlines()


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("requested,research_seconds,expected", [(2, 20, 2), (20, 2, 2), (20, 20, 10)])
def test_launch_keeps_earliest_original_dispatch_host_and_research_cutoffs(
        tmp_path, monkeypatch, runner_mode, requested, research_seconds, expected):
    boot_id = host_clock.boot_id()
    native_now = [100.]
    monkeypatch.setattr(module.time, "time", lambda: 1000.)
    monkeypatch.setattr(host_clock, "boottime", lambda: native_now[0])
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


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("uptime,limit", [("500.50", 501.0), ("502.00", 501.5)])
def test_vm_cutoff_charges_clock_transport_and_uses_only_container_boot(
        tmp_path, monkeypatch, runner_mode, uptime, limit):
    monkeypatch.setattr(host_clock, "boot_id", lambda: "host")
    times = iter([100., 100.25, 101., 101.25, 101.5, 101.99])
    monkeypatch.setattr(host_clock, "boottime", lambda: next(times))
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}},
        (0, b"vm\n500.50 998.72\n", b""), {"created": True},
        (0, b"", b""), (0, b"", b""), (0, f"vm\n{uptime} 998.72\n".encode(), b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(runner_mode=runner_mode, container_boot_id="vm",
        research_deadline=dict(boot_id="host", at_boottime=102.),
        collection_deadline=dict(boot_id="host", at_boottime=150.)))
    backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=1.,
        execution_deadline=dict(boot_id="host", at_boottime=103.))
    probe, options = transport.commands[1]
    assert probe[-4:] == [CONTAINER, "cat", "/proc/sys/kernel/random/boot_id", "/proc/uptime"]
    assert options["timeout"] == 1.75
    prepare = transport.commands[2][0]
    request = next(json.loads(part) for part in prepare if part.startswith('{"call_id":'))
    assert request["execution_deadline"] == dict(boot_id="vm", at_boottime=501.5)
    assert transport.commands[-2][0] == probe
    assert transport.commands[-2][1]["timeout"] == .75
    launch = transport.commands[-1][0]
    if runner_mode == "shell":
        assert prepare[-1] == "vm"
        assert "execution_deadline_centiseconds=50150" in prepare[-2]
        assert launch[-1] == str(int(limit * 100))
    else:
        assert launch[-2:] == ["--vm-cutoff", str(limit)]


@pytest.mark.parametrize("sample,reason", [
    (b"rebooted\n80.00 4.20", "boot changed"),
    (b"vm\n500.50 998.72", "cutoff reached during container clock sampling")])
def test_vm_pause_or_reboot_during_final_sample_preserves_claim_without_launch(
        tmp_path, monkeypatch, sample, reason):
    monkeypatch.setattr(host_clock, "boot_id", lambda: "host")
    times = iter([100., 100., 101., 101.25, 102.])
    monkeypatch.setattr(host_clock, "boottime", lambda: next(times))
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}},
        (0, b"vm\n500.50 998.72\n", b""), {"created": True},
        (0, b"", b""), (0, b"", b""), (0, sample, b"")])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(container_boot_id="vm",
        research_deadline=dict(boot_id="host", at_boottime=102.),
        collection_deadline=dict(boot_id="host", at_boottime=150.)))
    with pytest.raises(module.BackendError, match=reason):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=time.time() + 30)
    assert sum("cp" in cmd for cmd, _ in transport.commands) == 2
    assert not any("launch" in cmd for cmd, _ in transport.commands)


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
@pytest.mark.parametrize("stage", ["sampling", "transfer"])
def test_vm_pause_past_host_cutoff_never_launches(tmp_path, monkeypatch, runner_mode, stage):
    monkeypatch.setattr(host_clock, "boot_id", lambda: "host")
    times = iter([100., 100.25, 102.] if stage == "sampling" else [100., 100.25, 101., 102.])
    monkeypatch.setattr(host_clock, "boottime", lambda: next(times))
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}},
        (0, b"vm\n500.50 998.72\n", b""), {"created": True},
        (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(runner_mode=runner_mode, container_boot_id="vm",
        research_deadline=dict(boot_id="host", at_boottime=120.),
        collection_deadline=dict(boot_id="host", at_boottime=150.)))
    with pytest.raises(module.BackendError, match="cutoff reached during .*" + stage):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=time.time() + 30,
            execution_deadline=dict(boot_id="host", at_boottime=102.))
    assert len(transport.commands) == (2 if stage == "sampling" else 5)
    assert not any("launch" in command for command, _ in transport.commands)


@pytest.mark.parametrize("sample,reason", [(b"rebooted\n80.00 4.20", "boot changed"),
    (b"vm\nnan 4.20", "Invalid container boot clock")])
def test_vm_boot_and_clock_must_match_before_transfer(tmp_path, monkeypatch, sample, reason):
    monkeypatch.setattr(host_clock, "boot_id", lambda: "host")
    monkeypatch.setattr(host_clock, "boottime", lambda: 100.)
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, (0, sample, b"")])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(container_boot_id="vm",
        research_deadline=dict(boot_id="host", at_boottime=120.),
        collection_deadline=dict(boot_id="host", at_boottime=150.)))
    with pytest.raises(module.BackendError, match=reason):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=time.time() + 30)
    assert len(transport.commands) == 2


def test_same_kernel_candidate_stage_timeout_refuses_launch(tmp_path, monkeypatch):
    from docker_execution import docker_backend
    clock = [100.]
    monkeypatch.setattr(host_clock, "boot_id", lambda: "host")
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    def expired(*args, **kwargs):
        clock[0] = 102.
        raise TimeoutError("candidate verification")
    monkeypatch.setattr(docker_backend, "verify_review_probe_candidate", expired)
    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
        (0, b"", b""), (0, b"", b"")])
    monkeypatch.setattr(module, "run_bounded", transport)
    candidate = tmp_path / "selected"
    candidate.write_bytes(b"selected")
    backend = module.DockerBackend(_config(research_deadline=dict(boot_id="host", at_boottime=102.)))
    with pytest.raises(docker_backend.LaunchDeadlineReached, match="candidate transfer"):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=time.time() + 5,
            scoped_selection=True, review_probe_candidate=_review_candidate(candidate))
    assert len(transport.commands) == 4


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


def test_shell_reader_never_reads_a_prefix_of_a_newline_name(tmp_path):
    from docker_execution.docker_backend import _READ_FILE_SHELL
    (tmp_path / "prefix").write_text("wrong file")
    name = "prefix\nrest"
    with pytest.raises(ValueError, match="explicit relative file"):
        module.DockerBackend(_config()).read_file("call-1", name, tmp_path / "copy", timeout_seconds=1.)
    result = subprocess.run(["/bin/bash", "-p", "-c", _READ_FILE_SHELL, "reader", str(tmp_path), name],
        capture_output=True, timeout=5)
    assert result.returncode == 5 and result.stdout == b""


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
    assert list(tmp_path.iterdir()) == [retained]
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


def test_retry_preserves_unowned_neighbor_and_never_publishes_while_streaming(tmp_path, monkeypatch):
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
    assert partial.read_bytes() == b"abandoned bytes"
    assert set(tmp_path.iterdir()) == {retained, partial}


@pytest.mark.parametrize("provider,suffix", [
    ("docker_execution", ".docker-part"), ("harbor_execution", ".harbor-part")])
def test_transfer_retry_preserves_sealed_suffix_output(tmp_path, monkeypatch, provider, suffix):
    from docker_execution import docker_backend
    transport_module = module if provider == "harbor_execution" else docker_backend
    running = {"Id": CONTAINER, "State": {"Running": True}}
    transport = FakeTransport([running, (0, b"first", b""), running, (4, b"partial", b""),
        running, (0, b"second", b"")])
    monkeypatch.setattr(transport_module, "run_bounded", transport)
    backend = transport_module.DockerBackend(_config())
    first, second = tmp_path / ("a" + suffix), tmp_path / "a"
    backend.read_file("call-1", "work/artifacts/" + first.name, first, timeout_seconds=1.)
    original = first.stat()
    with pytest.raises(module.FileChanged):
        backend.read_file("call-1", "work/artifacts/a", second, timeout_seconds=1.)
    assert set(tmp_path.iterdir()) == {first}
    backend.read_file("call-1", "work/artifacts/a", second, timeout_seconds=1.)
    assert set(tmp_path.iterdir()) == {first, second}
    assert first.stat().st_ino == original.st_ino and first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"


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
    assert not list(tmp_path.iterdir())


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
    assert not list(tmp_path.iterdir())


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
def test_extract_probe_request_validates_before_transport(tmp_path, monkeypatch, runner_mode):
    from docker_execution import experiments as docker_experiments, runner

    transport = FakeTransport([{"Id": CONTAINER, "State": {"Running": True}}, {"created": True},
        (0, b"", b""), (0, b"", b""), _state()])
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(runner_mode=runner_mode))
    adapter = docker_experiments.DockerExecution(dict(
        _config(runner_mode=runner_mode),
        record_dir=str(tmp_path / "records"),
        scope=dict(step=2, role="E"),
    ))
    assert adapter.supports_extract_probe is True
    with pytest.raises(ValueError, match="must be boolean"):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50., extract_probe=1)
    with pytest.raises(ValueError, match="mutually exclusive"):
        backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50.,
            extract_probe=True, review_probe_candidate={})
    assert transport.commands == []

    backend.launch("call-1", tmp_path, "entry.py", [], deadline_epoch=50., extract_probe=True)
    command = transport.commands[1][0]
    request = next(json.loads(part) for part in command if part.startswith('{"call_id":'))
    runner.validate_request(request)
    assert request["extract_probe"] is True and "scoped_selection" not in request
    assert "review_probe_candidate" not in request
    if runner_mode == "shell":
        assert "\nextract_probe=true\n" in command[-1]
    with pytest.raises(ValueError, match="invalid extraction probe"):
        runner.validate_request(dict(request, extract_probe=1))
    with pytest.raises(ValueError, match="mutually exclusive"):
        runner.validate_request(dict(request, review_probe_candidate={}))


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


def _vm_launch(tmp_path, runner_mode, *, stage):
    from docker_execution import runner

    invoke, root, marker, request = _native_queue_call(tmp_path, runner_mode)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    request["execution_deadline"] = dict(boot_id=boot, at_boottime=now + 30)
    path = root / "control/request.json"
    runner.atomic_json(path, request)
    if runner_mode == "shell":
        with (root / "control/request.sh").open("a") as settings:
            settings.write(f"execution_boot_id={boot}\nexecution_deadline_centiseconds={int((now + 30) * 100)}\n")
            if stage == "entry":
                settings.write('if [[ "$operation" == execute ]]; then execution_deadline_centiseconds=1; fi\n')
    backend = module.DockerBackend(_config(container_root=str(tmp_path),
        python_argv=[sys.executable], runner_mode=runner_mode))
    if runner_mode == "python":
        source = Path(runner.__file__).read_text()
        if stage == "entry":
            # Force the child clock past the deadline after the supervisor
            # releases its gate. The supervisor clock still has ample time.
            gate = '    gate = read_json(control / "execute.json")'
            assert source.count(gate) == 1
            source = source.replace(gate, gate + "\n    deadline = 0.")
        (root / "control/runner.py").write_text(source)
        if stage == "author":
            with (root / "code/entry.py").open("a") as script:
                script.write("raise SystemExit(124)\n")
    limit = now - .01 if stage == "launch" else now + 8
    option = [str(int(limit * 100))] if runner_mode == "shell" else ["--vm-cutoff", str(limit)]
    command = backend._runner("call-1", "launch", *option)
    try:
        subprocess.run(command[command.index(CONTAINER) + 1:], check=True, timeout=4, capture_output=True)
        terminal = _native_terminal(invoke)
        assert terminal["state"] == "failed" and terminal["cleanup_confirmed"] is True
        assert marker.exists() is (stage == "author")
        assert runner.read_json(path) == request
        return terminal
    finally:
        invoke("cancel")


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux task-container BOOTTIME")
@pytest.mark.parametrize("runner_mode", ["python", "shell"])
def test_native_vm_launch_enforces_tighter_limit_without_changing_request(tmp_path, runner_mode):
    terminal = _vm_launch(tmp_path, runner_mode, stage="launch")
    assert terminal["reason"] == "timeout"


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux task-container BOOTTIME")
@pytest.mark.parametrize("runner_mode,stage", [("python", "entry"), ("shell", "entry"), ("python", "author")])
def test_vm_guard_at_exec_boundary(tmp_path, runner_mode, stage):
    terminal = _vm_launch(tmp_path, runner_mode, stage=stage)
    assert terminal["returncode"] == 124
    assert terminal["reason"] == ("exited" if stage == "author" else "timeout")


@pytest.mark.process_e2e
def test_extract_probe_reads_original_in_place_with_read_only_slot(tmp_path, monkeypatch):
    code = tmp_path / "frozen-code"
    code.mkdir()
    original = tmp_path / "original.csv"
    original.write_text("original bytes\n")
    original.chmod(0o500)
    (tmp_path / "public").mkdir()
    shared = tmp_path / "public/shared.csv"
    shared.write_text("public dependency")
    call_root = tmp_path / "calls/call-1"
    interpreter = [sys.executable, "-B"]
    entry = "extract.py"
    script = '''import fcntl, os, sys
from pathlib import Path
original = Path(sys.argv[1])
assert Path.cwd().name == 'work'
assert Path('project/original.csv').read_text() == original.read_text()
assert os.access('project/original.csv', os.X_OK)
Path('project/original.csv').write_text('independent scratch')
assert Path('project/public/shared.csv').read_text() == 'public dependency'
lock = next(fd for fd in range(3, 256) if Path('/proc/self/fd', str(fd)).is_symlink()
    and os.readlink('/proc/self/fd/' + str(fd)).endswith('/.execution.lock'))
assert fcntl.fcntl(lock, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
for action in (
    lambda: Path('project/public/shared.csv').write_text('forbidden'),
    lambda: os.open(original, os.O_WRONLY),
    lambda: os.truncate(original, 0),
    lambda: os.chmod(original, 0o600),
):
    try:
        action()
    except PermissionError:
        pass
    else:
        raise AssertionError('original data must be write-protected by Landlock/seccomp')
Path('scratch').write_text('scratch')
print(original.read_text(), end='')
print('extraction diagnostic', file=sys.stderr)
'''
    (code / entry).write_text(script)
    uploads = []

    def transport(command, **options):
        if "inspect" in command:
            response = json.dumps({"Id": CONTAINER, "State": {"Running": True}}).encode()
            return SimpleNamespace(returncode=0, stdout=response, stderr=b"")
        if "cp" in command:
            source, target = command[-2:]
            assert target.startswith(CONTAINER + ":")
            destination = Path(target.split(":", 1)[1])
            uploads.append(destination)
            if source.endswith("/."):
                shutil.copyfile(code / entry, destination / entry)
            else:
                shutil.copyfile(source, destination)
            if destination.name == "runner.py":
                runner_source = destination.read_text()
                destination.write_text(runner_source.replace("    digest, size = hashlib.sha256(), 0",
                    "    raise AssertionError('extraction must never hash candidate or task data')"))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        result = subprocess.run(command[command.index(CONTAINER) + 1:], capture_output=True, timeout=4)
        return SimpleNamespace(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)

    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(container_root=str(tmp_path / "calls"),
        runner_mode="python", python_argv=interpreter,
        workspace_projection=dict(source=str(tmp_path), copy=["original.csv"], share=["public"])))
    backend.launch("call-1", code, entry, [str(original)], deadline_epoch=time.time() + 8, extract_probe=True)
    try:
        terminal = _native_terminal(lambda _: backend.state("call-1"))
    finally:
        backend.cancel("call-1")
    error = (call_root / "control/stderr.raw").read_text()
    assert terminal["state"] == "succeeded", (terminal, error)
    assert error == "extraction diagnostic\n"
    assert (call_root / "control/stdout.raw").read_text() == "original bytes\n"
    assert original.read_text() == "original bytes\n"
    assert shared.read_text() == "public dependency"
    assert (call_root / "work/scratch").read_text() == "scratch"
    assert (call_root.parent / ".execution.lock").read_bytes() == b""
    assert uploads == [call_root / "code", call_root / "control/runner.py"]


@pytest.mark.process_e2e
def test_shell_runner_ignores_inherited_probe_environment(tmp_path):
    invoke, root, marker, _ = _native_queue_call(
        tmp_path, "shell", scoped=False, seconds=8., environment=dict(os.environ,
            extract_probe="true", review_probe_candidate_size="123",
            review_probe_candidate_sha256="a" * 64, workspace_projection_source="/missing/ambient"))
    first = invoke("launch")
    assert first["state"] in {"running", "succeeded"}
    terminal = _native_terminal(lambda _: invoke("status"))
    assert terminal["state"] == "succeeded"
    assert marker.exists()
    assert not (root / "candidate").exists()
    assert not (root / "work/project").exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize("metadata,scoped", [
    ("review_probe_candidate_size=8\nreview_probe_candidate_sha256=" + "a" * 64 + "\n", "false"),
    ("review_probe_candidate_size=8\nreview_probe_candidate_sha256=" + "a" * 64 + "\n", None),
    ("review_probe_candidate_size=8\n", "true"),
    ("review_probe_candidate_sha256=" + "a" * 64 + "\n", "true"),
    ("extract_probe=true\nreview_probe_candidate_sha256=" + "a" * 64 + "\n", "true"),
    ("extract_probe=true\nreview_probe_candidate_size=8\n", "true"),
    ("extract_probe=true\nreview_probe_candidate_size=8\nreview_probe_candidate_sha256=" + "a" * 64 + "\n", "true"),
])
def test_shell_runner_rejects_invalid_probe_request_in_both_entry_points(tmp_path, metadata, scoped):
    _, root, marker, _ = _native_queue_call(tmp_path, "shell", scoped=False)
    request_sh = root / "control/request.sh"
    settings = request_sh.read_text().replace("scoped_selection=false\n", "")
    if scoped is not None:
        settings += "scoped_selection=" + scoped + "\n"
    request_sh.write_text(settings + metadata)
    for op in ("launch", "supervise"):
        result = subprocess.run(["/bin/bash", str(root / "control/runner.sh"), op, str(root)],
            capture_output=True, text=True, timeout=4)
        assert result.returncode == 5
    assert not marker.exists()
    assert not (root / "control/launched").exists()
    assert not (root / "control/supervisor.pid").exists()


def _shell_probe_backend(tmp_path, monkeypatch, *, outcome=None, container_root=None, workspace_projection=None):
    """Execute shipped shell transport locally, copying only its exact uploads."""
    code = tmp_path / "frozen-code"
    code.mkdir()
    container_root = tmp_path / "calls" if container_root is None else container_root
    root = container_root / "call-1"
    uploads = []

    def transport(command, **options):
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        if "cp" in command:
            source, target = command[-2:]
            destination = Path(target.split(":", 1)[1])
            uploads.append(destination)
            if source.endswith("/."):
                shutil.copyfile(code / "probe.sh", destination / "probe.sh")
            else:
                shutil.copyfile(source, destination)
            if destination.name == "candidate":
                if outcome == "size_changed":
                    destination.write_bytes(b"")
                elif outcome == "same_size_changed":
                    destination.write_bytes(b"x" * destination.stat().st_size)
                elif outcome == "symlinked":
                    destination.unlink()
                    destination.symlink_to(tmp_path / "selected.txt")
                elif outcome == "missing":
                    destination.unlink()
                elif outcome == "directory":
                    destination.unlink()
                    destination.mkdir()
            if destination.name == "runner.sh" and outcome in {"sha256_unavailable", "chmod_failed"}:
                # Simulate a required utility failing inside the task container.
                utility = "sha256sum" if outcome == "sha256_unavailable" else "chmod"
                tools = tmp_path / "tools"
                tools.mkdir()
                wrapper = tools / utility
                wrapper.write_text("#!/bin/bash\nexit 127\n")
                wrapper.chmod(0o755)
                with (root / "control/request.sh").open("a") as request:
                    request.write("export PATH=" + shlex.quote(str(tools)) + ':"$PATH"\n')
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        result = subprocess.run(command[command.index(CONTAINER) + 1:], capture_output=True, timeout=4)
        return SimpleNamespace(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)

    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(container_root=str(container_root),
        runner_mode="shell", python_argv=["/bin/bash"],
        **({"workspace_projection": workspace_projection} if workspace_projection is not None else {})))
    return backend, code, root, uploads


@pytest.mark.process_e2e
@pytest.mark.parametrize("inherited_scoped", [False, True])
def test_shell_extract_probe_reads_original_in_place_with_shared_slot(tmp_path, monkeypatch, inherited_scoped):
    if inherited_scoped:
        monkeypatch.setenv("scoped_selection", "true")
    backend, code, root, uploads = _shell_probe_backend(tmp_path, monkeypatch,
        workspace_projection=dict(source=str(tmp_path), copy=["original.csv"], share=["frozen-code"]))
    original = tmp_path / "original.csv"
    original.write_text("original bytes\n")
    original.chmod(0o500)
    ready = tmp_path / "probe-ready"
    gate = tmp_path / "probe-release"
    (code / "probe.sh").write_text('''set -eu
[[ "$PWD" == */work ]]
[[ ! -e ../candidate ]]
[[ -x project/original.csv ]]
[[ -L project/frozen-code && -f project/frozen-code/probe.sh ]]
[[ ! -e project/probe-ready ]]
cmp project/original.csv "$1"
printf independent > project/original.csv
printf ready > "$2"
while [[ ! -e "$3" ]]; do sleep .02; done
cat "$1"
printf scratch > scratch
printf 'extraction diagnostic\n' >&2
''')
    # A separate shared holder proves extraction never requests an exclusive slot.
    root.parent.mkdir(parents=True)
    with (root.parent / ".execution.lock").open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_SH)
        backend.launch("call-1", code, "probe.sh", [str(original), str(ready), str(gate)],
            deadline_epoch=time.time() + 8, extract_probe=True)
        try:
            _wait_native_condition(ready.exists, "shell extraction did not reach its gate")
            # Release our holder so only the runner can prevent an exclusive lock.
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            with (root.parent / ".execution.lock").open("a+") as independent:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(independent.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(independent.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            gate.touch()
            terminal = _native_terminal(lambda _: backend.state("call-1"))
        finally:
            backend.cancel("call-1")
    error = (root / "control/stderr.raw").read_text()
    assert terminal["state"] == "succeeded", (terminal, error)
    assert terminal["cleanup_confirmed"] is True and terminal["returncode"] == 0
    assert error == "extraction diagnostic\n"
    assert (root / "control/stdout.raw").read_text() == "original bytes\n"
    assert original.read_text() == "original bytes\n"
    assert (root / "work/scratch").read_text() == "scratch"
    settings = (root / "control/request.sh").read_text()
    assert "extract_probe=true\n" in settings and "scoped_selection=true" not in settings
    assert uploads == [root / "code", root / "control/runner.sh"]
    assert _native_lock_available(root.parent / ".execution.lock", fcntl.LOCK_EX)


@pytest.mark.process_e2e
@pytest.mark.parametrize("outcome,diagnostic", [
    ("verified", None),
    ("size_changed", "Review probe candidate size verification failed."),
    ("same_size_changed", "Review probe candidate SHA-256 mismatch."),
    ("symlinked", "Review probe candidate must be a regular file, not a symlink."),
    ("missing", "Review probe candidate must be a regular file, not a symlink."),
    ("directory", "Review probe candidate must be a regular file, not a symlink."),
    ("sha256_unavailable", "Review probe candidate SHA-256 verification unavailable or failed."),
    ("chmod_failed", "Review probe candidate read-only mode could not be set."),
])
def test_shell_review_probe_verifies_exact_candidate_before_science(tmp_path, monkeypatch, outcome, diagnostic):
    backend, code, root, uploads = _shell_probe_backend(tmp_path, monkeypatch, outcome=outcome)
    candidate = tmp_path / "selected.txt"
    candidate.write_text("selected original bytes")
    binding = _review_candidate(candidate)
    (code / "probe.sh").write_text('''set -eu
[[ "$PWD" == */work ]]
printf started > scientist-started
[[ -f ../candidate && ! -L ../candidate ]]
[[ $(stat -c %a ../candidate) == 444 ]]
[[ $(cat ../candidate) == 'selected original bytes' ]]
# An independent shared lock must fail while this review holds its exclusive slot.
if flock -n -s ../../.execution.lock true; then exit 1; fi
cat ../candidate
printf 'review observation\n' >&2
''')
    backend.launch("call-1", code, "probe.sh", [], deadline_epoch=time.time() + 8,
        scoped_selection=True, review_probe_candidate=binding)
    try:
        terminal = _native_terminal(lambda _: backend.state("call-1"))
    finally:
        backend.cancel("call-1")
    error = (root / "control/stderr.raw").read_text()
    assert terminal["cleanup_confirmed"] is True, (terminal, error)
    assert terminal["state"] == ("succeeded" if diagnostic is None else "failed"), (terminal, error)
    assert candidate.read_text() == "selected original bytes"
    assert uploads == [root / "code", root / "candidate", root / "control/runner.sh"]
    settings = (root / "control/request.sh").read_text()
    assert "scoped_selection=true\n" in settings
    assert "review_probe_candidate_size=" + str(binding["size_bytes"]) + "\n" in settings
    assert "review_probe_candidate_sha256=" + binding["sha256"] + "\n" in settings
    request = json.loads((root / "control/request.json").read_text())
    assert request["review_probe_candidate"] == {key: binding[key]
        for key in ("reference", "size_bytes", "sha256")}
    if diagnostic is None:
        assert terminal["returncode"] == 0
        assert (root / "work/scientist-started").read_text() == "started"
        assert stat.S_IMODE((root / "candidate").stat().st_mode) == 0o444
        assert (root / "control/stdout.raw").read_text() == candidate.read_text()
        assert error == "review observation\n"
    else:
        assert terminal["returncode"] == 1
        assert terminal["reason"] == "candidate_verification_failed"
        assert not (root / "work/scientist-started").exists()
        assert (root / "control/stdout.raw").read_bytes() == b""
        assert error == diagnostic + "\n"
    assert not (root / "control/candidate.sha256").exists()
    # Both successful and rejected candidates release the native exclusive slot.
    with (root.parent / ".execution.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.process_e2e
def test_shell_review_probe_accepts_newline_scratch_path(tmp_path, monkeypatch):
    backend, code, root, _ = _shell_probe_backend(tmp_path, monkeypatch,
        container_root=tmp_path / "line1\nline2")
    candidate = tmp_path / "selected.txt"
    candidate.write_text("selected original bytes")
    (code / "probe.sh").write_text('cat ../candidate\nprintf started > scientist-started\n')
    backend.launch("call-1", code, "probe.sh", [], deadline_epoch=time.time() + 8,
        scoped_selection=True, review_probe_candidate=_review_candidate(candidate))
    try:
        terminal = _native_terminal(lambda _: backend.state("call-1"))
    finally:
        backend.cancel("call-1")
    assert terminal["state"] == "succeeded", (terminal, (root / "control/stderr.raw").read_text())
    assert terminal["returncode"] == 0 and terminal["cleanup_confirmed"] is True
    assert (root / "control/stdout.raw").read_text() == candidate.read_text()
    assert (root / "work/scientist-started").read_text() == "started"
    assert _native_lock_available(root.parent / ".execution.lock", fcntl.LOCK_EX)


@pytest.mark.process_e2e
@pytest.mark.parametrize("verified", [False, True])
def test_shell_review_probe_skips_cleanup_for_exited_verifier(tmp_path, verified):
    invoke, root, marker, _ = _native_queue_call(tmp_path, "shell")
    candidate = root / "candidate"
    candidate.write_bytes(b"candidate")
    binding = _review_candidate(candidate)
    with (root / "control/request.sh").open("a") as request:
        request.write("review_probe_candidate_size=" + str(binding["size_bytes"] + (not verified)) + "\n"
            "review_probe_candidate_sha256=" + binding["sha256"] + "\n" + r'''
# Observe supervisor cleanup calls without changing their native behavior.
kill() {
  if [[ ${FUNCNAME[1]-} == verify_review_candidate && $1 != -0 ]]; then
    printf 'kill %s\n' "$*" >> "$control/verifier-cleanup"
  fi
  builtin kill "$@"
}
sleep() {
  if [[ ${FUNCNAME[1]-} == verify_review_candidate && $1 == .2 ]]; then
    printf 'sleep %s\n' "$*" >> "$control/verifier-cleanup"
  fi
  command sleep "$@"
}
''')
    invoke("launch")
    try:
        terminal = _native_terminal(invoke)
    finally:
        invoke("cancel")
    assert terminal["state"] == ("succeeded" if verified else "failed")
    assert terminal["reason"] == ("exited" if verified else "candidate_verification_failed")
    assert terminal["returncode"] == (0 if verified else 1)
    assert terminal["cleanup_confirmed"] is True
    assert marker.exists() is verified
    assert not (root / "control/verifier-cleanup").exists()
    assert _native_lock_available(root.parent / ".execution.lock", fcntl.LOCK_EX)


@pytest.mark.process_e2e
@pytest.mark.parametrize("outcome,utility", [
    ("cancelled", "stat"), ("timeout", "sha256sum"), ("cancelled", "chmod"),
])
def test_shell_review_probe_stops_slow_verification_before_science(tmp_path, monkeypatch, outcome, utility):
    backend, code, root, _ = _shell_probe_backend(tmp_path, monkeypatch)
    candidate = tmp_path / "selected.txt"
    candidate.write_text("selected original bytes")
    (code / "probe.sh").write_text('printf started > scientist-started\n')
    checkpoint = tmp_path / "verifier.json"
    completed = tmp_path / "verification-completed"
    tools = tmp_path / "tools"
    tools.mkdir()
    original_utility = shutil.which(utility)
    assert original_utility is not None
    wrapper = tools / utility
    wrapper.write_text(f'''#!{sys.executable}
import json, os, sys, time
from pathlib import Path
if {utility!r} == 'chmod' and sys.argv[1:] != ['0444', {str(root / 'candidate')!r}]:
    os.execv({original_utility!r}, [{original_utility!r}, *sys.argv[1:]])
checkpoint = Path({str(checkpoint)!r})
partial = checkpoint.with_suffix('.part')
partial.write_text(json.dumps(dict(pid=os.getpid(), pgid=os.getpgrp(),
    slot_open=Path('/proc/self/fd/9').exists())))
partial.replace(checkpoint)
time.sleep(20)
Path({str(completed)!r}).touch()
''')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    backend.launch("call-1", code, "probe.sh", [],
        deadline_epoch=time.time() + (1.5 if outcome == "timeout" else 8),
        scoped_selection=True, review_probe_candidate=_review_candidate(candidate))
    verifier = None
    try:
        _wait_native_condition(checkpoint.exists, "candidate verifier did not start")
        verifier = json.loads(checkpoint.read_text())
        assert verifier["slot_open"] is False
        assert not _native_lock_available(root.parent / ".execution.lock", fcntl.LOCK_SH)
        stopped_at = time.monotonic()
        if outcome == "cancelled":
            backend.cancel("call-1")
        terminal = _native_terminal(lambda _: backend.state("call-1"))
        assert time.monotonic() - stopped_at < 3.
        assert terminal["state"] == ("cancelled" if outcome == "cancelled" else "failed"), terminal
        assert terminal["reason"] == outcome
        assert terminal["returncode"] == (None if outcome == "cancelled" else 124)
        assert terminal["cleanup_confirmed"] is True
        assert not (root / "work/scientist-started").exists()
        assert not completed.exists()
        assert _native_process_state(verifier["pid"]) is None
        with pytest.raises(ProcessLookupError):
            os.killpg(verifier["pgid"], 0)
        assert _native_lock_available(root.parent / ".execution.lock", fcntl.LOCK_EX)
    finally:
        backend.cancel("call-1")
        if verifier is not None:
            try:
                os.killpg(verifier["pgid"], signal.SIGKILL)
            except ProcessLookupError:
                pass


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
    _, root, marker, _ = _native_queue_call(tmp_path, "shell", seconds=20.)
    (root / "code/entry.py").write_text(
        "from pathlib import Path\nimport ctypes, json, os, sys, time\n"
        # Newer timeout sets PR_SET_PDEATHSIG; clear it to isolate the scientific
        # process's own fd/9 lock ownership after killing the timeout leader.
        "if sys.platform == 'linux':\n"
        "    libc = ctypes.CDLL(None)\n"
        "    if hasattr(libc, 'prctl'):\n"
        "        libc.prctl(1, 0, 0, 0, 0)\n"
        "target = Path(sys.argv[1])\n"
        "partial = target.with_suffix('.part')\n"
        "partial.write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}))\n"
        "partial.replace(target)\n"
        "time.sleep(20)\n")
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
@pytest.mark.parametrize("scoped,extract_probe", [(False, False), (True, False), (False, True)])
def test_shell_without_flock_keeps_normal_jobs_and_rejects_probes_before_science(tmp_path, scoped, extract_probe):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("date", "mv", "mkdir", "cat", "setsid", "sleep", "timeout", "mkfifo", "rm"):
        original = shutil.which(name)
        assert original is not None
        (tools / name).symlink_to(original)
    environment = dict(os.environ, PATH=str(tools))
    invoke, root, marker, _ = _native_queue_call(tmp_path, "shell", scoped=scoped, environment=environment)
    if extract_probe:
        with (root / "control/request.sh").open("a") as request:
            request.write("extract_probe=true\n")
    invoke("launch")
    try:
        terminal = _native_terminal(invoke)
    finally:
        invoke("cancel")
    assert terminal["cleanup_confirmed"] is True
    requires_lock = scoped or extract_probe
    assert terminal["state"] == ("failed" if requires_lock else "succeeded")
    assert terminal["reason"] == ("serialization_unavailable" if requires_lock else "exited")
    assert marker.exists() is not requires_lock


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


def _review_candidate(path):
    return dict(reference="artifact/candidate-1/deliverable.txt", path=str(path),
        size_bytes=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())


@pytest.mark.parametrize('runner_mode',['python','shell'])
def test_consultation_extract_probe_original_a_binding(runner_mode):
    from docker_execution import experiments
    execution=object.__new__(experiments.DockerExecution)
    execution.config=dict(scope={'role':'A','step':3},runner_mode=runner_mode,extract_probe_only=True)
    execution.frozen_interface=None
    accepted=dict(scope=execution.config['scope'],config_record=execution.config,
        debug_probe=True,extract_probe=True)
    assert execution._check_accepted(accepted,None) is accepted
    for changed in (dict(accepted,review_probe_candidate={}),dict(accepted,extract_probe=False),
            {key:value for key,value in accepted.items() if key!='extract_probe'}):
        with pytest.raises(experiments.e.IntegrityError,match='extraction probe execution'):
            execution._check_accepted(changed,None)
    del execution.config['extract_probe_only']
    with pytest.raises(experiments.e.IntegrityError,match='extraction probe execution'):
        execution._check_accepted(accepted,None)


@pytest.mark.parametrize("runner_mode", ["python", "shell"])
def test_review_probe_capability_and_original_a_binding(tmp_path, runner_mode):
    from docker_execution import experiments
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("original")
    execution = object.__new__(experiments.DockerExecution)
    execution.config = dict(scope={"role": "A"}, runner_mode=runner_mode)
    execution.frozen_interface = None
    assert execution.supports_review_probe is True
    accepted = dict(scope=execution.config["scope"], config_record=execution.config,
        debug_probe=True, review_probe_candidate=_review_candidate(candidate))
    assert execution._check_accepted(accepted, None) is accepted
    without_candidate = dict(accepted)
    del without_candidate["review_probe_candidate"]
    with pytest.raises(experiments.e.IntegrityError, match="review probe execution"):
        execution._check_accepted(without_candidate, None)
    with pytest.raises(ValueError, match="requires an exclusive slot"):
        module.DockerBackend(_config(runner_mode=runner_mode)).launch("call-1", tmp_path,
            "entry.py", [], deadline_epoch=time.time() + 5,
            review_probe_candidate=accepted["review_probe_candidate"])


@pytest.mark.process_e2e
@pytest.mark.parametrize("outcome", ["protected", "host_changed", "uploaded_changed", "unavailable",
                                     "metadata_unavailable"])
def test_review_probe_exact_transport_and_inherited_work_write_scope(tmp_path, monkeypatch, outcome):
    """Exercise real shipped runner through a finite Docker-command transport."""
    code = tmp_path / "frozen-code"
    code.mkdir()
    originals = tmp_path / "originals"
    originals.mkdir()
    candidate = originals / "selected.txt"
    candidate.write_text("selected original bytes")
    (originals / "unselected.txt").write_text("must not be uploaded")
    binding = _review_candidate(candidate)
    if outcome == "host_changed":
        candidate.write_text("changed host source")
    protected = tmp_path / "protected.txt"
    protected.write_text("protected original bytes")
    protected_metadata = (stat.S_IMODE(protected.stat().st_mode), protected.stat().st_mtime_ns)
    call_root = tmp_path / "calls/call-1"
    script = '''from pathlib import Path
import errno, fcntl, json, os, struct, subprocess, sys
work = Path.cwd()
candidate = work.parent / 'candidate'
protected = Path(sys.argv[1])
assert Path('../candidate').read_text() == 'selected original bytes'
def denied(action):
    try:
        action()
    except OSError as error:
        assert error.errno in (errno.EACCES, errno.EPERM, errno.EXDEV), error
    else:
        raise AssertionError('write escaped original work')
for target in (candidate, protected, work.parent / 'code/entry.py', work.parent / 'control/request.json'):
    denied(lambda: target.write_text('overwrite'))
    denied(lambda: os.truncate(target, 0))
    denied(lambda: target.rename(work / 'stolen'))
    denied(lambda: os.chmod(target, 0o777))
    denied(lambda: os.chown(target, os.getuid(), os.getgid()))
    denied(lambda: os.utime(target, (1, 1)))
    denied(lambda: os.setxattr(target, 'user.review-probe', b'changed'))
    denied(lambda: os.removexattr(target, 'user.review-probe'))
with protected.open('rb') as opened:
    assert fcntl.ioctl(opened.fileno(), 0x5451) == 0  # Benign FIOCLEX.
    assert not os.isatty(opened.fileno())
    denied(lambda: os.fchmod(opened.fileno(), 0o777))
    denied(lambda: os.fchown(opened.fileno(), os.getuid(), os.getgid()))
    denied(lambda: os.utime(opened.fileno(), (1, 1)))
    denied(lambda: fcntl.ioctl(opened.fileno(), 0x40086602, struct.pack('@L', 0)))  # FS_IOC_SETFLAGS.
    denied(lambda: fcntl.ioctl(opened.fileno(), 0x401c5820, bytes(28)))  # FS_IOC_FSSETXATTR.
denied(lambda: (protected.parent / 'outside-created').write_text('create'))
(work / 'local').write_text('allowed')
(work / 'local').rename(work / 'renamed')
(work / 'subdirectory').mkdir()
(work / 'subdirectory' / 'child').write_text('allowed')
os.chdir('/')
denied(lambda: protected.write_text('after chdir'))
child = subprocess.run([sys.executable, '-B', '-c',
    "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('child escaped')", str(protected)],
    capture_output=True)
assert child.returncode != 0
assert 'PermissionError' in child.stderr.decode()
child = subprocess.run([sys.executable, '-B', '-c',
    "import os, sys; os.chmod(sys.argv[1], 0o777)", str(protected)], capture_output=True)
assert child.returncode != 0
assert 'PermissionError' in child.stderr.decode()
assert protected.read_text() == 'protected original bytes'
print('candidate inspected; writes confined')
print('review observation', file=sys.stderr)
'''
    (code / "entry.py").write_text(script)
    commands, uploaded = [], []
    def transport(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"Id": CONTAINER, "State": {"Running": True}}).encode(), stderr=b"")
        if "cp" in command:
            source, target = command[-2:]
            destination = Path(target.split(":", 1)[1])
            uploaded.append((source, destination))
            if source.endswith("/."):
                shutil.copyfile(code / "entry.py", destination / "entry.py")
            else:
                shutil.copyfile(source, destination)
            if destination.name == "candidate" and outcome == "uploaded_changed":
                destination.write_text("changed uploaded bytes")
            if destination.name == "runner.py" and outcome == "unavailable":
                text = destination.read_text()
                original = "abi = syscall(444, ctypes.c_void_p(), ctypes.c_size_t(0), ctypes.c_uint(1))"
                assert original in text
                destination.write_text(text.replace(original, "abi = 2"))
            if destination.name == "runner.py" and outcome == "metadata_unavailable":
                text = destination.read_text()
                original = "def _restrict_review_probe_metadata():"
                assert original in text
                destination.write_text(text.replace(original, original +
                    "\n    raise RuntimeError('review probe metadata protection unavailable')\n"))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        native = command[command.index(CONTAINER) + 1:]
        completed = subprocess.run(native, capture_output=True, timeout=4)
        return SimpleNamespace(returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)
    monkeypatch.setattr(module, "run_bounded", transport)
    backend = module.DockerBackend(_config(container_root=str(tmp_path / "calls"),
        python_argv=[sys.executable, "-B", "-u"]))
    if outcome == "host_changed":
        from docker_execution.docker_backend import LaunchTransferFailed
        with pytest.raises(LaunchTransferFailed, match="candidate bytes changed"):
            backend.launch("call-1", code, "entry.py", [str(protected)],
                deadline_epoch=time.time() + 8, scoped_selection=True, review_probe_candidate=binding)
        assert not (call_root / "control/launch.json").exists()
        assert not (call_root / "candidate").exists()
        return
    backend.launch("call-1", code, "entry.py", [str(protected)],
        deadline_epoch=time.time() + 8, scoped_selection=True, review_probe_candidate=binding)
    try:
        terminal = _native_terminal(lambda _: backend.state("call-1"))
    finally:
        backend.cancel("call-1")
    assert terminal["cleanup_confirmed"] is True
    assert terminal["state"] == ("succeeded" if outcome == "protected" else "failed"), {
        "terminal": terminal,
        "stdout": (call_root / "control/stdout.raw").read_text(errors="replace"),
        "stderr": (call_root / "control/stderr.raw").read_text(errors="replace"),
    }
    assert protected.read_text() == "protected original bytes"
    assert (stat.S_IMODE(protected.stat().st_mode), protected.stat().st_mtime_ns) == protected_metadata
    assert candidate.read_text() == "selected original bytes"
    assert (code / "entry.py").read_text() == script
    assert not (tmp_path / "outside-created").exists()
    request = json.loads((call_root / "control/request.json").read_text())
    assert request["review_probe_candidate"] == {key: binding[key]
        for key in ("reference", "size_bytes", "sha256")}
    assert len(uploaded) == 3
    assert uploaded[-1][1] == call_root / "candidate"
    assert not (call_root / "unselected.txt").exists()
    if outcome == "protected":
        assert (call_root / "work/renamed").read_text() == "allowed"
        assert (call_root / "control/stdout.raw").read_text() == "candidate inspected; writes confined\n"
        assert (call_root / "control/stderr.raw").read_text() == "review observation\n"
    else:
        assert not (call_root / "work/local").exists()
        diagnostic = ("candidate bytes changed" if outcome == "uploaded_changed" else
            "metadata protection unavailable" if outcome == "metadata_unavailable" else "requires Landlock ABI 3")
        assert diagnostic in (call_root / "control/stderr.raw").read_text()


def test_review_probe_host_source_refuses_symlink_components(tmp_path):
    from docker_execution import runner
    original = tmp_path / "original"
    original.mkdir()
    candidate = original / "selected"
    candidate.write_text("exact")
    binding = _review_candidate(candidate)
    alias = tmp_path / "alias"
    alias.symlink_to(original, target_is_directory=True)
    with pytest.raises(OSError):
        runner.verify_review_probe_candidate("/", str(alias / "selected")[1:], binding)
