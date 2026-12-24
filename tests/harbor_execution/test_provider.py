"""Host lifecycle contracts; fake transport creates no processes or containers."""
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import host_clock


from harbor_execution.config import configure
from harbor_execution.docker_backend import BackendError, FileMissing, FileChanged, FileInvalid
from harbor_execution.experiments import HarborExecution, REGISTRATION, build
from scidiscovery.operations.execution import LocalFileDescriptor
from scidiscovery.operations.runtime_plugins import RuntimePluginContext
from scidiscovery.research_loop import experiments as e, protocol


CONTAINER = "a" * 64


class FakeBackend:
    def __init__(self):
        self.launches = []
        self.reads = []
        self.cancels = []
        self.native = {}
        self.files = {}
        self.lose_reply = False
        self.on_read = None
        self.after_read = None
        self.before_launch = None
        self.on_cancel = None
        self.timeouts = []
        self.execution_deadlines = []

    def state(self, call_id):
        return self.native.get(call_id, dict(call_id=call_id, state="unknown", returncode=None,
            cleanup_confirmed=False, native_identity=None))

    def launch(self, call_id, code_root, entry, arguments, *, deadline_epoch, execution_deadline=None):
        if self.before_launch is not None:
            self.before_launch(call_id)
        self.launches.append((call_id, code_root, entry, arguments, deadline_epoch))
        self.execution_deadlines.append(execution_deadline)
        self.native[call_id] = dict(call_id=call_id, state="running", returncode=None,
            cleanup_confirmed=False, native_identity=dict(container_id=CONTAINER))
        if self.lose_reply:
            raise BackendError("private transport target " + CONTAINER)
        return self.native[call_id]

    def terminal(self, call_id, state="succeeded"):
        self.native[call_id] = dict(call_id=call_id, state=state, returncode=0 if state == "succeeded" else -15,
            started_at=10, finished_at=11, cleanup_confirmed=True,
            native_identity=dict(container_id=CONTAINER, supervisor_pid=123))

    def cancel(self, call_id):
        self.cancels.append(call_id)
        if self.on_cancel is not None:
            return self.on_cancel(call_id)
        self.terminal(call_id, "cancelled")
        return self.native[call_id]

    def read_file(self, call_id, relative, destination, *, max_bytes, timeout_seconds):
        self.reads.append((call_id, relative))
        self.timeouts.append(timeout_seconds)
        assert 0 < timeout_seconds < float("inf")
        if self.on_read is not None:
            self.on_read(relative)
        if relative not in self.files:
            raise FileMissing("private missing file")
        data = self.files[relative]
        if isinstance(data, Exception):
            raise data
        assert max_bytes is None  # Legacy byte configuration never caps originals.
        with destination.open("xb") as stream:
            stream.write(data)
        destination.chmod(0o400)
        if self.after_read is not None:
            self.after_read(relative)


@pytest.fixture
def registered(tmp_path, monkeypatch):
    discovery = tmp_path / "discovery"
    added = False
    for plugin in ("harbor_execution", "docker_execution"):
        if tuple(importlib.metadata.entry_points().select(group=e.GROUP, name=plugin)):
            continue
        metadata = discovery / (plugin + "_source.dist-info")
        metadata.mkdir(parents=True)
        (metadata / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: " + plugin.replace("_", "-") + "-source\nVersion: 0\n")
        (metadata / "entry_points.txt").write_text(
            "[scidiscovery.execution_interfaces]\n" + plugin + " = " + plugin + ".experiments:REGISTRATION\n")
        added = True
    if added:
        monkeypatch.syspath_prepend(str(discovery))
        return discovery


def case(tmp_path, registered, extra=None, *, command_options=None, executor="harbor_execution:experiment"):
    scope = dict(step=1, role="W", job_ref=dict(path=str(tmp_path / "job.json")),
        execution_key=dict(path=str(tmp_path / "intent.json")), mechanism_ref=None,
        handoff_protocol=protocol.CURRENT)
    config = e.freeze(dict(configure(dict(container_id=CONTAINER, container_root="/tmp/scid-trial", **(extra or {})), None,
        binding="experiment"), record_dir=str(tmp_path / "records"), scope=scope,
        admission=dict(version=1, mode="hard")), executor)
    backend = FakeBackend()
    from docker_execution.experiments import DockerExecution
    adapter_type = HarborExecution if executor == "harbor_execution:experiment" else DockerExecution
    adapter = adapter_type({key: value for key, value in config.items() if key != "execution_interface"},
        frozen_interface=config["execution_interface"], backend=backend)
    source = tmp_path / "experiment.py"
    source.write_text("print('scientific stdout')\n")
    descriptor = LocalFileDescriptor(name="0001-call", local_path=str(source), size_bytes=source.stat().st_size,
        media_type="text/x-python")
    prepared = adapter.prepare(descriptor, preparation_profile="research_loop.v1", exchange_directory=adapter.records.root)
    accepted = adapter.records.accept(prepared, adapter.acceptance_metadata(prepared,
        command_options=command_options), config["execution_interface"])
    return config, adapter, backend, prepared, accepted


@pytest.mark.parametrize("executor", ["docker_execution:experiment"])
@pytest.mark.parametrize("requested,max_seconds,expected", [(None, 30, 3), (8, 30, 8),
    (None, .5, .5), (8, 5, 5)], ids=["default", "override", "fractional-cap", "override-cap"])
def test_default_timeout_is_accepted_once_and_explicit_option_can_exceed_it(
        tmp_path, registered, monkeypatch, executor, requested, max_seconds, expected):
    options = None if requested is None else dict(timeout_seconds=requested)
    config, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(max_seconds=max_seconds, default_timeout_seconds=3), command_options=options, executor=executor)
    original = e.encoded(config)
    monkeypatch.setattr(time, "time", lambda: 100.)
    dispatch(adapter, prepared, accepted)
    retained_request = 3 if requested is None else requested
    assert accepted["timeout_seconds"] == retained_request
    assert accepted["config_record"]["default_timeout_seconds"] == 3
    assert backend.launches[0][-1] == 100. + expected
    directory = adapter.records.directory(prepared.name)
    path = directory / adapter._record_name("dispatch.json")
    accepted_bytes = (directory / "accepted.json").read_bytes()
    intent_bytes = path.read_bytes()
    monkeypatch.setattr(time, "time", lambda: 200.)
    assert adapter.submit(prepared) == (prepared.name, "running")
    assert adapter.lookup_submission(prepared) == (prepared.name, "running")
    assert len(backend.launches) == 1
    assert (directory / "accepted.json").read_bytes() == accepted_bytes
    assert path.read_bytes() == intent_bytes
    assert e.encoded(config) == original


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
def test_legacy_container_configuration_has_no_implicit_timeout(tmp_path, registered, executor):
    config, _, _, _, accepted = case(tmp_path, registered, executor=executor)
    assert "default_timeout_seconds" not in config
    assert "timeout_seconds" not in accepted


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
@pytest.mark.parametrize("configured", [False, True])
def test_workspace_projection_reaches_real_backend_and_original_target_only_when_declared(
        tmp_path, registered, executor, configured):
    from docker_execution.docker_backend import DockerBackend
    projection = dict(source="/app", copy=["source/config"], share=[".cache/packages"])
    extra = dict(workspace_projection=projection) if configured else {}
    _, adapter, _, _, _ = case(tmp_path, registered, extra, executor=executor)
    original = e.encoded(adapter.config)
    real = type(adapter)(adapter.config, frozen_interface=adapter.frozen_interface)
    assert isinstance(real.backend, DockerBackend)
    for binding in (real.backend.config, real._target):
        assert ("workspace_projection" in binding) is configured
        if configured:
            assert binding["workspace_projection"] == projection
    assert e.encoded(real.config) == original


def test_workspace_projection_rejects_escape_and_cross_kind_prefix_overlap():
    from docker_execution.config import validate
    config = dict(container_id=CONTAINER, container_root="/tmp/scid-trial")
    projection = dict(source="/app", copy=["source/config"], share=[".cache/packages"])
    assert validate(dict(config, workspace_projection=projection))["workspace_projection"] == projection
    with pytest.raises(ValueError):
        validate(dict(config, workspace_projection=dict(source="/app", copy=["../escape"], share=[])))
    with pytest.raises(ValueError):
        validate(dict(config, workspace_projection=dict(source="/app", copy=["source"], share=["source/cache"])))


@pytest.mark.parametrize("timeout", [None, True, 0, -1, 1.5, "2"])
def test_container_default_timeout_requires_positive_integer(timeout):
    from docker_execution.config import configure as docker_configure
    for configure_backend in (configure, docker_configure):
        with pytest.raises(ValueError, match="positive integer"):
            configure_backend(dict(container_id=CONTAINER, container_root="/tmp/scid-trial",
                default_timeout_seconds=timeout), None, binding="experiment")


@pytest.mark.parametrize("requested,max_seconds,expected", [(3, 30, 3), (100, 5, 5)])
def test_requested_timeout_is_an_immutable_per_call_cap_without_config_mutation(
        tmp_path, registered, monkeypatch, requested, max_seconds, expected):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(max_seconds=max_seconds), command_options=dict(timeout_seconds=requested, arguments=["--x"]))
    original = json.loads(json.dumps(adapter.config))
    monkeypatch.setattr("harbor_execution.experiments.time.time", lambda: 100.)
    dispatch(adapter, prepared, accepted)
    assert accepted["timeout_seconds"] == requested
    assert accepted["arguments"] == ["--x"]
    assert backend.launches[0][-1] == 100. + expected
    assert adapter.config == original
    assert config["max_seconds"] == max_seconds
    intent = json.loads((adapter.records.directory(prepared.name) / "harbor-dispatch.json").read_text())
    assert intent["deadline_epoch"] == 100. + expected
    monkeypatch.setattr("harbor_execution.experiments.time.time", lambda: 200.)
    assert adapter.submit(prepared) == (prepared.name, "running")
    assert len(backend.launches) == 1
    assert adapter.records.accepted(prepared.name)["timeout_seconds"] == requested


@pytest.mark.parametrize("timeout", [True, 0, 1.5])
def test_requested_timeout_rejects_nonpositive_or_noninteger_values(tmp_path, registered, timeout):
    _, adapter, _, prepared, _ = case(tmp_path, registered)
    with pytest.raises(e.CallerError, match="positive integer"):
        adapter.acceptance_metadata(prepared, command_options=dict(timeout_seconds=timeout))


def test_boot_bound_requested_timeout_starts_at_dispatch_and_survives_reconciliation(
        tmp_path, registered, monkeypatch):
    boot_id = host_clock.boot_id()
    now = host_clock.boottime()
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(max_seconds=30, research_deadline=dict(boot_id=boot_id, at_boottime=now + 20),
            collection_deadline=dict(boot_id=boot_id, at_boottime=now + 40)),
        command_options=dict(timeout_seconds=2))
    monkeypatch.setattr(host_clock, "boottime", lambda: now)
    dispatch(adapter, prepared, accepted)
    assert backend.execution_deadlines == [dict(boot_id=boot_id, at_boottime=now + 2)]
    intent = json.loads((adapter.records.directory(prepared.name) / "harbor-dispatch.json").read_text())
    assert intent["execution_deadline"] == backend.execution_deadlines[0]
    assert adapter.submit(prepared) == (prepared.name, "running")
    assert len(backend.launches) == 1


@pytest.mark.parametrize("remaining", ["research_deadline", "collection_deadline"])
def test_vm_requires_both_host_cutoffs_without_changing_legacy_bindings(remaining):
    from docker_execution.config import validate
    legacy = dict(container_id=CONTAINER, container_root="/tmp/scid-trial",
        **{remaining: dict(boot_id="host", at_boottime=120.)})
    assert "container_boot_id" not in validate(legacy)
    with pytest.raises(ValueError, match="research_deadline and collection_deadline"):
        validate(dict(legacy, container_boot_id="vm"))


@pytest.mark.parametrize("executor", ["harbor_execution:experiment", "docker_execution:experiment"])
def test_vm_dispatch_preserves_host_deadline_and_reboot_blocks_only_new_collection(
        tmp_path, registered, monkeypatch, executor):
    boot = host_clock.boot_id()
    now = host_clock.boottime()
    cutoff = dict(boot_id=boot, at_boottime=now + 2)
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=cutoff,
        collection_deadline=dict(boot_id=boot, at_boottime=now + 40)), executor=executor)
    dispatch(adapter, prepared, accepted)
    assert backend.execution_deadlines == [cutoff]
    assert adapter._target["container_boot_id"] == "vm"
    backend.terminal(prepared.name)
    monkeypatch.setattr(host_clock, "boot_id", lambda: "new-host")
    result = adapter.result(prepared.name)
    assert result["native_state"] == "succeeded"
    assert "another boot" in result["public_error"]["diagnostic"]
    assert "host boot changed" in adapter.status_details(prepared.name)["note"]
    assert adapter.submit(prepared) == (prepared.name, "succeeded")
    assert len(backend.launches) == 1 and not backend.reads


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
@pytest.mark.parametrize("stage", ["dispatch", "inspect", "sample", "sample_timeout", "transfer"])
def test_vm_deadline_before_launch_seals_host_failure_without_container_logs(
        tmp_path, registered, monkeypatch, executor, stage):
    boot = host_clock.boot_id()
    clock = [102. if stage == "dispatch" else 100.]
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    config, adapter, _, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=102.),
        collection_deadline=dict(boot_id=boot, at_boottime=150.)), executor=executor)
    adapter.backend = adapter._make_backend(adapter.config)
    commands = []
    def transport(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            if stage == "inspect":
                clock[0] = 102.
            output = e.encoded(dict(Id=CONTAINER, State=dict(Running=True)))
        elif "/proc/uptime" in command:
            if stage in {"sample", "sample_timeout"}:
                clock[0] = 102.
            if stage == "sample_timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"", stderr=b"")
            output = b"vm\n500.25 45.08\n"
        elif "cp" in command:
            clock[0] = 102.
            output = b""
        else:
            assert any(part.startswith('{"call_id":') for part in command)
            output = e.encoded(dict(created=True))
        return SimpleNamespace(returncode=0, stdout=output, stderr=b"")
    monkeypatch.setattr(adapter.backend, "_transport", transport)
    call = prepared.name
    directory = adapter.records.directory(call)
    assert dispatch(adapter, prepared, accepted) == (call, "failed")
    original = {name: (directory / name).read_bytes() for name in
        ("accepted.json", adapter._record_name("dispatch.json"), "terminal.json", "submission.json")}
    terminal = json.loads(original["terminal.json"])
    assert terminal["launch_sent"] is False and terminal["returncode"] is None
    assert terminal["cleanup_confirmed"] is True and terminal["reason"] == "deadline_before_launch"
    assert adapter.lookup_submission(prepared) == (call, "failed")
    assert adapter.submit(prepared) == (call, "failed")
    assert adapter.cancel_original(call) == "failed"
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    assert observed["public_result"]["public_error"]["terminal_reason"] == terminal["reason"]
    assert (directory / "stdout.raw").read_bytes() == b""
    assert "Host dispatch deadline" in (directory / "stderr.raw").read_text()
    assert len(adapter.collect_original(call)) == 2
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert len(commands) == {"dispatch": 0, "inspect": 1, "sample": 2, "sample_timeout": 2, "transfer": 5}[stage]
    assert all((directory / name).read_bytes() == data for name, data in original.items())


@pytest.mark.parametrize("expired", [True, False])
def test_vm_interrupted_dispatch_recovers_only_a_durable_host_refusal(tmp_path, registered, monkeypatch, expired):
    boot = host_clock.boot_id()
    clock = [102. if expired else 101.]
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=102.),
        collection_deadline=dict(boot_id=boot, at_boottime=150.)))
    directory = adapter.records.directory(prepared.name)
    path = directory / adapter._record_name("dispatch.json")
    write = e.write
    def interrupt_after_dispatch(destination, value, **kwargs):
        write(destination, value, **kwargs)
        if destination == path:
            raise OSError("interrupted after dispatch")
    with monkeypatch.context() as interrupted:
        interrupted.setattr(e, "write", interrupt_after_dispatch)
        with pytest.raises(OSError, match="interrupted after dispatch"):
            dispatch(adapter, prepared, accepted)
    original = path.read_bytes()
    assert not (directory / "terminal.json").exists()
    clock[0] = 105.
    recovered = type(adapter)(adapter.config, frozen_interface=adapter.frozen_interface, backend=backend)
    if expired:
        assert json.loads(original)["host_refused_at_boottime"] == 102.
        monkeypatch.setattr(backend, "state", lambda call: pytest.fail("host-only refusal queried Docker"))
        assert recovered.lookup_submission(prepared) == (prepared.name, "failed")
        assert e.record_observation(config, recovered, prepared.name)["status"] == "known_failed"
    else:
        assert "host_refused_at_boottime" not in json.loads(original)
        assert recovered.lookup_submission(prepared) == (prepared.name, "unknown")
        assert not (directory / "terminal.json").exists()
    assert path.read_bytes() == original and not backend.launches


@pytest.mark.parametrize("sample,stage,detail", [
    (2, "reboot", "boot changed"), (2, "malformed", "Invalid container boot clock"),
    (2, "timeout", "TimeoutExpired"), (2, "exit", "exit 17"),
    (6, "reboot", "boot changed"), (6, "malformed", "Invalid container boot clock"),
    (6, "timeout", "TimeoutExpired"), (6, "exit", "exit 17"), (6, "launch", None)])
def test_vm_final_sample_failure_is_distinct_from_unconfirmed_launch(
        tmp_path, registered, monkeypatch, sample, stage, detail):
    boot = host_clock.boot_id()
    monkeypatch.setattr(host_clock, "boottime", lambda: 100.)
    config, adapter, _, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=120.),
        collection_deadline=dict(boot_id=boot, at_boottime=150.)))
    adapter.backend = adapter._make_backend(adapter.config)
    commands = []

    def transport(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            output = e.encoded(dict(Id=CONTAINER, State=dict(Running=True)))
        elif "/proc/uptime" in command:
            output = b"vm\n500.25 45.08\n"
            if len(commands) == sample:
                if stage == "timeout":
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                if stage == "exit":
                    return SimpleNamespace(returncode=17, stdout=b"", stderr=b"private diagnostics")
                if stage == "malformed":
                    output = b"private"
                if stage == "reboot":
                    output = b"other\n2.00 1.00\n"
        elif "cp" in command:
            output = b""
        elif "launch" in command:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        else:
            output = e.encoded(dict(created=True, runner_present=False))
        return SimpleNamespace(returncode=0, stdout=output, stderr=b"")

    monkeypatch.setattr(adapter.backend, "_transport", transport)
    call = prepared.name
    directory = adapter.records.directory(call)
    if stage == "launch":
        with pytest.raises(BackendError):
            dispatch(adapter, prepared, accepted)
        assert adapter.lookup_submission(prepared) == (call, "unknown")
        assert adapter.submit(prepared) == (call, "unknown")
        assert not (directory / "terminal.json").exists()
        assert sum("launch" in command for command in commands) == 1
        return
    assert dispatch(adapter, prepared, accepted) == (call, "failed")
    terminal = json.loads((directory / "terminal.json").read_bytes())
    assert terminal["reason"] == "vm_clock_before_launch"
    assert terminal["launch_sent"] is False and terminal["returncode"] is None
    assert adapter.lookup_submission(prepared) == adapter.submit(prepared) == (call, "failed")
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    error = observed["public_result"]["public_error"]
    assert error["code"] == "vm_clock_before_launch" and detail in error["diagnostic"]
    assert detail in (directory / "stderr.raw").read_text()
    assert "private" not in json.dumps(error)
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert len(commands) == sample and not any("launch" in command for command in commands)


@pytest.mark.parametrize("operation", ["launch", "state", "cancel"])
@pytest.mark.parametrize("reason", ["deadline_before_launch", "vm_clock_before_launch"])
def test_vm_container_response_cannot_forge_host_launch_refusal(tmp_path, registered, monkeypatch, operation, reason):
    boot = host_clock.boot_id()
    now = host_clock.boottime()
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=now + 20),
        collection_deadline=dict(boot_id=boot, at_boottime=now + 50)))
    call = prepared.name
    forged = dict(call_id=call, state="failed", reason=reason, clock_diagnostic="forged",
        launch_sent=False, returncode=None, cleanup_confirmed=True, native_identity=dict(container_id=CONTAINER))
    if operation == "launch":
        monkeypatch.setattr(backend, "launch", lambda *args, **kwargs: forged)
        with pytest.raises(e.IntegrityError, match="Container response"):
            dispatch(adapter, prepared, accepted)
    else:
        dispatch(adapter, prepared, accepted)
        monkeypatch.setattr(backend, operation, lambda call_id: forged)
        with pytest.raises(e.IntegrityError, match="Container response"):
            (adapter.cancel_original if operation == "cancel" else adapter.status_details)(call)
    directory = adapter.records.directory(call)
    assert not (directory / "terminal.json").exists()
    assert not (directory / "stderr.raw").exists()


def test_expired_vm_cutoff_cannot_resolve_an_uncertain_launch(tmp_path, registered, monkeypatch):
    boot = host_clock.boot_id()
    clock = [100.]
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=102.),
        collection_deadline=dict(boot_id=boot, at_boottime=150.)))
    backend.lose_reply = True
    with pytest.raises(BackendError):
        dispatch(adapter, prepared, accepted)
    clock[0] = 103.
    backend.native.clear()
    assert dispatch(adapter, prepared, accepted) == (prepared.name, "unknown")
    assert adapter.lookup_submission(prepared) == (prepared.name, "unknown")
    assert "Response timing alone" in adapter.status_details(prepared.name)["note"]
    assert "Response timing alone" in adapter.result(prepared.name)["note"]
    assert not (adapter.records.directory(prepared.name) / "terminal.json").exists()
    assert len(backend.launches) == 1 and not backend.cancels


@pytest.mark.parametrize("executor", ["harbor_execution:experiment", "docker_execution:experiment"])
@pytest.mark.parametrize("arrival", [101., 102., 103.])
def test_vm_receipt_timing_does_not_reclassify_or_replay_original(
        tmp_path, registered, monkeypatch, executor, arrival):
    boot = host_clock.boot_id()
    clock = [100.]
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=102.),
        collection_deadline=dict(boot_id=boot, at_boottime=150.)), executor=executor)
    call = prepared.name
    dispatch(adapter, prepared, accepted)
    clock[0] = arrival
    assert adapter.status_details(call)["state"] == "running"
    backend.terminal(call)
    scientific_files(backend)
    assert adapter.lookup_submission(prepared) == (call, "succeeded")
    directory = adapter.records.directory(call)
    raw = (directory / "terminal.json").read_bytes()
    assert json.loads(raw).get("host_cutoff_observation") == ("late" if arrival >= 102. else None)
    assert "host_cutoff_observation" not in backend.native[call]
    clock[0] = 120.
    details = adapter.status_details(call)
    assert details["state"] == "succeeded" and details["returncode"] == 0
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_success"
    for view in (details, observed["public_result"]):
        assert ("Response timing alone" in view.get("note", "")) is (arrival >= 102.)
    assert (directory / "stdout.raw").read_bytes() == backend.files["control/stdout.raw"]
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert (directory / "terminal.json").read_bytes() == raw
    assert len(backend.launches) == 1 and not backend.cancels


def test_container_response_cannot_forge_host_clock_observation(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    backend.terminal(prepared.name)
    backend.native[prepared.name]["host_cutoff_observation"] = "late"
    with pytest.raises(e.IntegrityError, match="host clock observation"):
        adapter.status_details(prepared.name)
    assert not (adapter.records.directory(prepared.name) / "terminal.json").exists()


def test_unavailable_host_boot_preserves_terminal_until_same_call_collection(
        tmp_path, registered, monkeypatch):
    boot = host_clock.boot_id()
    now = host_clock.boottime()
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        container_boot_id="vm", research_deadline=dict(boot_id=boot, at_boottime=now + 10),
        collection_deadline=dict(boot_id=boot, at_boottime=now + 60)))
    call = prepared.name
    dispatch(adapter, prepared, accepted)
    backend.terminal(call, "failed")
    scientific_files(backend)

    def unavailable():
        raise PermissionError("private boot context")

    with monkeypatch.context() as patch:
        patch.setattr(host_clock, "boot_id", unavailable)
        assert adapter.status_details(call)["state"] == "failed"
        result = adapter.result(call)
        assert result["native_state"] == "failed" and result["returncode"] == -15
        assert "host clock was unavailable" in result["note"]
        assert "PermissionError" in result["public_error"]["diagnostic"]
        assert "private boot context" not in json.dumps(result)
        assert not backend.reads
    assert len(adapter.collect_original(call)) == 4
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    assert "host clock was unavailable" in observed["public_result"]["note"]
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert len(backend.launches) == 1 and not backend.cancels


@pytest.mark.parametrize("preexisting", [False, True])
def test_runner_setup_failure_collects_without_claiming_native_logs(tmp_path, registered, preexisting):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    call = prepared.name
    backend.terminal(call, "failed")
    backend.native[call].update(reason="runner_error", science_started=False, returncode=None)
    if preexisting:
        backend.files["control/stdout.raw"] = b"earlier unrelated bytes"
    result = adapter.result(call)
    assert result["result"]["status"] == "not_started"
    assert result["public_error"]["code"] == "runner_error"
    assert (adapter.records.directory(call) / "stdout.raw").read_bytes() == b""
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert not backend.reads and len(backend.launches) == 1


def test_runner_setup_failure_cannot_discard_executed_call(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    backend.terminal(prepared.name, "failed")
    backend.native[prepared.name].update(reason="runner_error", science_started=False, returncode=7)
    with pytest.raises(e.IntegrityError, match="setup refusal"):
        adapter.status_details(prepared.name)


def subreaper_refusal(tmp_path, registered):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    backend.terminal(prepared.name, "failed")
    backend.native[prepared.name].update(reason="subreaper_unavailable", subreaper_errno=22, returncode=None,
        log_bytes=dict(stdout=0, stderr=0), log_truncated=dict(stdout=False, stderr=False))
    backend.files = {"control/stdout.raw": b"", "control/stderr.raw": b""}
    return config, adapter, backend, prepared.name


def test_subreaper_refusal_collects_only_original_streams(tmp_path, registered):
    config, adapter, backend, call = subreaper_refusal(tmp_path, registered)
    feedback = adapter.status_details(call)["public_error"]
    assert feedback["code"] == "subreaper_unavailable" and "PR_SET_CHILD_SUBREAPER" in feedback["diagnostic"]
    assert "Linux errno 22" in feedback["diagnostic"]
    assert feedback["returncode"] is None and feedback["cleanup_confirmed"] is True
    result = adapter.result(call)
    assert result["public_error"] == feedback and result["result"]["status"] == "not_started"
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    assert e.reconcile_saved_observation(config, adapter, call) == observed
    assert backend.reads == [(call, name) for name in backend.files] and len(backend.launches) == 1


def test_subreaper_refusal_rejects_nonempty_stream(tmp_path, registered):
    _, adapter, backend, call = subreaper_refusal(tmp_path, registered)
    backend.files["control/stderr.raw"] = b"unexpected"
    with pytest.raises(e.IntegrityError, match="streams contradict"):
        adapter.result(call)
    directory = adapter.records.directory(call)
    assert (directory / "stderr.raw").read_bytes() == b"unexpected"
    assert not (directory / "completed.json").exists()


@pytest.mark.parametrize("conflict", [
    dict(state="succeeded", returncode=0), dict(returncode=-15), dict(subreaper_errno=True),
    dict(log_bytes=dict(stdout=1, stderr=0)), dict(log_truncated=dict(stdout=False, stderr=True)),
    dict(native_identity=dict(container_id=CONTAINER, science=dict(pid=123))),
])
def test_subreaper_refusal_rejects_conflicting_execution_facts(tmp_path, registered, conflict):
    _, adapter, backend, call = subreaper_refusal(tmp_path, registered)
    backend.native[call].update(conflict)
    with pytest.raises(e.IntegrityError, match="subreaper refusal"):
        adapter.status_details(call)
    assert not (adapter.records.directory(call) / "terminal.json").exists()


def test_protected_probe_signal_preserves_known_failure_and_cleanup():
    feedback = HarborExecution._terminal_feedback(dict(reason="probe_sigsys", returncode=-31,
        cleanup_confirmed=True))["public_error"]
    assert feedback["returncode"] == -31 and feedback["cleanup_confirmed"] is True
    assert "SIGSYS" in feedback["diagnostic"]
    assert "whether the entry script ran" in feedback["diagnostic"]
    assert "No unprotected retry" in feedback["diagnostic"]
    assert not HarborExecution._terminal_feedback(dict(reason="exited", returncode=-31))


def test_real_cli_run_accepts_harbor_timeout_without_local_directory_option(
        tmp_path, registered, monkeypatch, capsys):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(max_seconds=30))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    assert adapter.result(prepared.name)["status"] == "known_success"
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda config: backend)
    config_path = tmp_path / "cli-config.json"
    config_path.write_text(json.dumps(config))
    source = tmp_path / "cli-experiment.py"
    source.write_text("print('CLI scientific output')\n")
    assert e.main(["--config", str(config_path), "run", "--script", str(source),
        "--timeout-seconds", "2"]) == 2  # A pending original has no terminal exit code yet.
    result = json.loads(capsys.readouterr().out)
    assert result["status"] in {"submitted", "running"}
    assert len(backend.launches) == 2
    original = adapter.records.accepted(result["call_id"])
    assert original["timeout_seconds"] == 2
    assert original["config_record"]["max_seconds"] == 30
    assert 0 < backend.launches[-1][-1] - time.time() <= 2
    call_id = result["call_id"]
    directory = adapter.records.directory(call_id)
    accepted_bytes = (directory / "accepted.json").read_bytes()
    dispatch_bytes = (directory / "harbor-dispatch.json").read_bytes()
    backend.native[call_id] = dict(call_id=call_id, state="failed", reason="timeout", returncode=-15,
        started_at=10., finished_at=10.75, elapsed_seconds=.75, cleanup_confirmed=True,
        native_identity=dict(container_id=CONTAINER, supervisor_pid=456))
    scientific_files(backend)
    backend.files["control/stdout.raw"] = b"partial scientific output before cutoff\n"
    assert e.main(["--config", str(config_path), "query", "--call-id", call_id]) == 0
    queried = json.loads(capsys.readouterr().out)
    assert queried["call_id"] == call_id and queried["state"] == "failed"
    assert queried["public_error"]["code"] == "execution_time_limit"
    assert queried["public_error"]["terminal_reason"] == "timeout"
    assert queried["public_error"]["elapsed_seconds"] == .75
    assert queried["public_error"]["cleanup_confirmed"] is True
    assert queried["public_error"]["returncode"] == -15
    assert e.main(["--config", str(config_path), "collect", "--call-id", call_id]) == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["status"] == "collected"
    assert collected["call_id"] == call_id and collected["timeout_seconds"] == 2
    assert collected["terminal_reason"] == "timeout" and collected["elapsed_seconds"] == .75
    assert collected["public_error"] == queried["public_error"]
    assert (directory / "stdout.raw").read_bytes() == b"partial scientific output before cutoff\n"
    completed = json.loads((directory / "completed.json").read_text())
    assert completed["status"] == "known_failed" and completed["native_state"] == "failed"
    assert completed["terminal_reason"] == "timeout" and completed["elapsed_seconds"] == .75
    assert any(Path(item["path"]).read_bytes() == b"def predict(x): return x\n"
        for item in completed["outputs"])
    reads = list(backend.reads)
    assert e.main(["--config", str(config_path), "collect", "--call-id", call_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "collected"
    assert e.main(["--config", str(config_path), "query", "--call-id", call_id]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["public_error"] == queried["public_error"]
    assert backend.reads == reads and len(backend.launches) == 2
    assert (directory / "accepted.json").read_bytes() == accepted_bytes
    assert (directory / "harbor-dispatch.json").read_bytes() == dispatch_bytes


@pytest.mark.parametrize("same_boot", [False, True])
@pytest.mark.parametrize("use_default", [False, True], ids=["explicit", "default"])
def test_explicit_timeout_uses_earliest_accepted_host_research_cutoff(
        tmp_path, registered, monkeypatch, same_boot, use_default):
    boot_id = host_clock.boot_id()
    native_now = host_clock.boottime()
    configured_cutoffs = (dict(research_deadline=dict(boot_id=boot_id, at_boottime=native_now + 15),
        collection_deadline=dict(boot_id=boot_id, at_boottime=native_now + 60)) if same_boot else {})
    config, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(max_seconds=30, deadline_epoch=time.time() + 60, **configured_cutoffs,
            **(dict(default_timeout_seconds=20) if use_default else {})))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    assert adapter.result(prepared.name)["status"] == "known_success"
    backend.launches.clear()
    backend.execution_deadlines.clear()
    cutoff = dict(boot_id=boot_id, at_boottime=native_now + 2)
    monkeypatch.setattr(e, "review_status", lambda config: dict(requested=False, reason=None,
        enforced=False, inflight_usage_unknown=False, research_wall_deadline=cutoff))
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda config: backend)
    monkeypatch.setattr(host_clock, "boottime", lambda: native_now)
    epoch = time.time()
    monkeypatch.setattr("harbor_execution.experiments.time.time", lambda: epoch)
    source = tmp_path / "remote-experiment.py"
    source.write_text("print('remote scientific output')\n")
    options = dict(arguments=[]) if use_default else dict(arguments=[], timeout_seconds=20)
    result = e.dispatch(config, source, command_options=options)
    original = adapter.records.accepted(result["call_id"])
    assert original["execution_research_deadline"] == cutoff
    assert original["timeout_seconds"] == 20
    if same_boot:
        assert backend.execution_deadlines == [cutoff]
        assert original["config_record"]["research_deadline"]["at_boottime"] == native_now + 15
    else:
        assert "research_deadline" not in original["config_record"]
        assert backend.execution_deadlines == [None]
    assert backend.launches[0][-1] == epoch + 2


def dispatch(adapter, prepared, accepted):
    adapter.dispatch_lease(accepted)
    return adapter.submit(prepared)


def scientific_files(backend):
    backend.files = {
        "control/stdout.raw": b"scientific stdout\n",
        "control/stderr.raw": b"",
        "work/artifacts/result.json": e.encoded(dict(version=1,
            metrics=[dict(name="loss", value=0.25, direction="minimize")],
            outputs=[dict(path="artifacts/regressor.py", label="candidate")],
            candidates=[dict(label="model one", artifact="artifacts/regressor.py", metric="loss")])),
        "work/artifacts/regressor.py": b"def predict(x): return x\n",
    }


def test_configuration_and_registration_are_local_only(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("configuration must not invoke Docker")
    monkeypatch.setattr("subprocess.Popen", forbidden)
    value = configure(dict(container_id=CONTAINER, container_root="/tmp/trial"), None, binding="experiment")
    assert value["python_argv"] == ["/usr/local/bin/python", "-B", "-u"]
    assert REGISTRATION.plugin_id == "harbor_execution"
    with pytest.raises(ValueError, match="outside /app"):
        configure(dict(container_id=CONTAINER, container_root="/app/scratch"), None, binding="experiment")
    context = RuntimePluginContext("harbor_execution", "local_worker", tmp_path / "config.json", b"{}", tmp_path,
        execution_host_services=object())
    with pytest.raises(e.UnsupportedExecution, match="formal reviewed-subject"):
        build(context)


def test_admission_and_lost_reply_reconcile_same_call_without_resubmission(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    assert adapter.status_details(prepared.name)["state"] == "accepted"
    assert adapter.lookup_submission(prepared) is None
    with pytest.raises(e.UnsupportedExecution, match="dispatch lease"):
        adapter.submit(prepared)
    backend.lose_reply = True
    backend.before_launch = lambda call: pytest.fail("dispatch intent must precede Docker effects") if not (
        adapter.records.directory(call) / "harbor-dispatch.json").exists() else None
    with pytest.raises(BackendError, match="private transport target"):
        dispatch(adapter, prepared, accepted)
    assert (adapter.records.directory(prepared.name) / "harbor-dispatch.json").exists()
    assert adapter.lookup_submission(prepared) == (prepared.name, "running")
    assert adapter.submit(prepared) == (prepared.name, "running")
    assert len(backend.launches) == 1
    assert backend.reads == []
    # A missing native marker after an uncertain dispatch remains unknown.
    backend.native.clear()
    assert adapter.lookup_submission(prepared) == (prepared.name, "unknown")
    adapter.dispatch_lease(accepted)
    assert adapter.submit(prepared) == (prepared.name, "unknown")
    assert len(backend.launches) == 1


@pytest.mark.parametrize("operation", ["status_details", "cancel_original"])
def test_backend_failure_reaches_operation_owner_without_erasing_original(tmp_path, registered, monkeypatch, operation):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    original = (adapter.records.directory(prepared.name) / "harbor-dispatch.json").read_bytes()
    failure = BackendError("synthetic original Docker response unavailable")
    def failed(*args, **kwargs):
        raise failure
    monkeypatch.setattr(backend, "state" if operation == "status_details" else "cancel", failed)
    with pytest.raises(BackendError) as caught:
        getattr(adapter, operation)(prepared.name)
    assert caught.value is failure
    assert len(backend.launches) == 1
    assert (adapter.records.directory(prepared.name) / "harbor-dispatch.json").read_bytes() == original


def test_call_owner_loads_acceptance_once_and_validation_is_pure(tmp_path, registered, monkeypatch):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    original = adapter.records.accepted
    calls = []
    def loaded(call_id):
        calls.append(call_id)
        return original(call_id)
    def forbidden(*args, **kwargs):
        pytest.fail("a validated call consumer must not reload acceptance")
    monkeypatch.setattr(adapter.records, "accepted", loaded)
    monkeypatch.setattr(adapter.records, "external", forbidden)
    adapter.dispatch_lease(accepted)
    assert calls == [prepared.name]
    calls.clear()
    assert adapter.status_details(prepared.name)["state"] == "accepted"
    assert calls == [prepared.name]
    # Once facts have been acquired, the validator cannot reopen any records.
    with monkeypatch.context() as pure:
        pure.setattr(e, "read", forbidden)
        pure.setattr(adapter.records, "accepted", forbidden)
        assert adapter._check_accepted(accepted, None) == accepted
    adapter.submit(prepared)
    calls.clear()
    assert adapter.status_details(prepared.name)["state"] == "running"
    assert calls == [prepared.name]
    calls.clear()
    assert adapter.cancel_original(prepared.name) == "cancelled"
    assert calls == [prepared.name]
    receipts = {}
    read = e.read
    def receipt_read(path, *args, **kwargs):
        name = Path(path).name
        if name in {"accepted.json", "submission.json", "harbor-dispatch.json", "terminal.json"}:
            receipts[name] = receipts.get(name, 0) + 1
        return read(path, *args, **kwargs)
    monkeypatch.setattr(e, "read", receipt_read)
    assert adapter.status_details(prepared.name)["state"] == "cancelled"
    assert receipts == {name: 1 for name in ("accepted.json", "submission.json", "harbor-dispatch.json", "terminal.json")}


def test_terminal_collection_preserves_candidates_and_downloads_once(tmp_path, registered, monkeypatch):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert backend.reads == []  # Query observes native facts only.
    parsed = []
    original = __import__("scidiscovery.research_loop.local_experiments", fromlist=["LocalExecution"]).LocalExecution.parse_result
    def parse(value, outputs):
        parsed.append(value)
        return original(value, outputs)
    monkeypatch.setattr("harbor_execution.experiments.LocalExecution.parse_result", parse)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success" and completed["native_state"] == "succeeded"
    assert completed["result"]["candidates"] == [dict(label="model one", artifact="artifacts/regressor.py", metric="loss")]
    reads = list(backend.reads)
    assert len(reads) == 4 and len(parsed) == 1
    proofs = {}
    original_proof = e.proof
    def proof_once(path, *args, **kwargs):
        proofs[str(path)] = proofs.get(str(path), 0) + 1
        return original_proof(path, *args, **kwargs)
    with monkeypatch.context() as replay:
        replay.setattr(e, "proof", proof_once)
        assert adapter.result(prepared.name) == completed
    assert proofs == {item["path"]: 1 for item in [*completed["proofs"], *completed["outputs"]]}
    collected = adapter.collect_original(prepared.name)
    assert len(collected) == 4 and backend.reads == reads and len(parsed) == 1
    observation = e.record_observation(config, adapter, prepared.name)
    assert observation["status"] == "known_success"
    names = {item["name"] for item in observation["scientific_outputs"]}
    assert {"regressor.py", "result.json", "execution-logs/stdout.txt", "execution-logs/stderr.txt"} <= names
    public = json.dumps(adapter.public_result(completed))
    details = json.dumps(adapter.status_details(prepared.name))
    assert CONTAINER not in public + details
    assert "native_identity" not in public + details
    assert "/tmp/scid-trial" not in public + details


@pytest.mark.parametrize("terminal_read", [1, 2, 3])
@pytest.mark.parametrize("native,expected", [("succeeded", "known_success"), ("failed", "known_failed")])
def test_short_submit_uses_one_status_snapshot(tmp_path, registered, monkeypatch, terminal_read, native, expected):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(same_turn_wait=False))
    scientific_files(backend)
    call = prepared.name
    directory = adapter.records.directory(call)
    state = backend.state
    queries = []

    def advance(original):
        queries.append(original)
        # The old result probe and trailing query could each discover a
        # terminal after the first pending observation, without freezing it.
        if len(queries) == terminal_read:
            backend.terminal(original, native)
        return state(original)

    monkeypatch.setattr(backend, "state", advance)
    result = e._submit_descriptor(config, adapter, e.lifecycle_capabilities(adapter), prepared, accepted)
    assert result["call_id"] == call and adapter.records.external(call) == call
    if terminal_read == 1:
        assert result["status"] == expected
        assert result["returncode"] == (0 if native == "succeeded" else -15)
        assert (directory / "execution-observation.json").is_file()
    else:
        assert result["status"] == "running"
        assert not (directory / "terminal.json").exists() and not backend.reads
    assert queries == [call]
    backend.terminal(call, native)
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == expected and observed["external_run_id"] == call
    assert observed["native_state"] == native
    assert len(backend.launches) == 1 and len(backend.reads) == 4


def test_short_submit_pending_without_query_capability_never_collects(tmp_path, registered, monkeypatch):
    from dataclasses import replace
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(same_turn_wait=False))
    capabilities = replace(e.lifecycle_capabilities(adapter), query=False)
    monkeypatch.setattr(adapter, "result", lambda call: pytest.fail("Pending submit attempted collection"))
    result = e._submit_descriptor(config, adapter, capabilities, prepared, accepted)
    assert result["status"] == "running" and result["call_id"] == prepared.name
    assert len(backend.launches) == 1 and not backend.reads


def test_short_submit_keeps_unknown_diagnostic_and_allows_independent_run(tmp_path, registered, monkeypatch):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(same_turn_wait=False))
    call = prepared.name
    directory = adapter.records.directory(call)
    with monkeypatch.context() as patch:
        patch.setattr(backend, "state", lambda original: dict(call_id=original, state="unknown",
            reason="cleanup unconfirmed", cleanup_confirmed=False))
        result = e._submit_descriptor(config, adapter, e.lifecycle_capabilities(adapter), prepared, accepted)
    assert result["status"] == "unknown" and result["call_id"] == call
    assert result["public_error"]["code"] == "native_terminal_missing"
    assert "cleanup unconfirmed" in result["public_error"]["diagnostic"]
    assert not backend.reads and not (directory / "execution-observation.json").exists()
    submission = (directory / "submission.json").read_bytes()
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda config: backend)
    source = tmp_path / "independent.py"
    source.write_text("print('independent')\n")
    other = e.dispatch(config, source)
    assert other["status"] == "running" and other["call_id"] != call
    assert [launch[0] for launch in backend.launches] == [call, other["call_id"]]
    assert (directory / "submission.json").read_bytes() == submission


def test_short_submit_keeps_first_collection_error_without_retry(tmp_path, registered, monkeypatch):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(same_turn_wait=False))
    call = prepared.name
    scientific_files(backend)
    backend.files["control/stdout.raw"] = BackendError("interrupted transfer")
    state = backend.state
    def finished(original):
        backend.terminal(original, "failed")
        return state(original)
    monkeypatch.setattr(backend, "state", finished)
    results = []
    original_result = adapter.result
    def collect(original):
        results.append(original)
        return original_result(original)
    monkeypatch.setattr(adapter, "result", collect)
    result = e._submit_descriptor(config, adapter, e.lifecycle_capabilities(adapter), prepared, accepted)
    assert result["call_id"] == call and result["status"] == "unknown"
    assert result["native_state"] == "failed" and result["returncode"] == -15
    assert result["public_error"]["code"] == "BackendError"
    assert "interrupted transfer" in result["public_error"]["diagnostic"]
    assert not (adapter.records.directory(call) / "execution-observation.json").exists()
    assert results == [call] and len(backend.launches) == 1


def test_same_turn_submit_binds_receipt_before_collecting_even_immediate_terminal(tmp_path, registered, monkeypatch):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(same_turn_wait=True))
    scientific_files(backend)
    launch = backend.launch
    def finished_at_launch(call_id, *args, **kwargs):
        launch(call_id, *args, **kwargs)
        backend.terminal(call_id)
        return backend.state(call_id)
    monkeypatch.setattr(backend, "launch", finished_at_launch)
    result = e._submit_descriptor(config, adapter, e.lifecycle_capabilities(adapter), prepared, accepted)
    assert result["call_id"] == prepared.name and result["status"] == "submitted"
    assert adapter.records.external(prepared.name) == prepared.name
    assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert backend.reads == [] and len(backend.launches) == 1
    directory = adapter.records.directory(prepared.name)
    assert (directory / "submission.json").exists()
    assert not (directory / "completed.json").exists()
    assert not (directory / "execution-observation.json").exists()
    # Native terminal visibility and a recoverable submission are insufficient
    # to consume a result. Only the existing collection path publishes it.
    observed = e.record_observation(config, adapter, prepared.name)
    assert observed["status"] == "known_success" and len(backend.reads) == 4
    original = (directory / "execution-observation.json").read_bytes()
    reads = list(backend.reads)
    assert e.record_observation(config, adapter, prepared.name) == observed
    assert len(adapter.collect_original(prepared.name)) == 4
    assert backend.reads == reads and len(backend.launches) == 1
    assert (directory / "execution-observation.json").read_bytes() == original


def test_missing_output_keeps_observations_and_allows_corrected_core_dispatch(tmp_path, registered, monkeypatch):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.files.pop("work/artifacts/regressor.py")
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["metrics"][0]["name"] == "loss"
    assert completed["result"]["candidates"] == []
    assert any(item["code"] == "declared_output_missing" for item in completed["result"]["diagnostics"])
    directory = adapter.records.directory(prepared.name)
    assert (directory / "terminal.json").exists() and (directory / "completed.json").exists()
    assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert backend.reads.count((prepared.name, "control/stdout.raw")) == 1
    reads = list(backend.reads)
    assert adapter.result(prepared.name) == completed and backend.reads == reads
    adapter.collect_original(prepared.name)
    assert e.record_observation(config, adapter, prepared.name)["status"] == "known_success"
    # Exercise real common next-call admission, rather than only adapter status.
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda config: backend)
    corrected = tmp_path / "corrected.py"
    corrected.write_text("print('corrected experiment')\n")
    next_call = e.dispatch(config, corrected)
    assert next_call["status"] == "running" and next_call["call_id"] != prepared.name
    assert len(backend.launches) == 2


@pytest.mark.parametrize("failure,code", [
    (FileInvalid("private file facts"), "declared_output_file_invalid"),
])
def test_permanent_invalid_artifact_preserves_other_observations(tmp_path, registered, failure, code):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    value = json.loads(backend.files["work/artifacts/result.json"])
    value["outputs"].append(dict(path="artifacts/good.py"))
    value["candidates"].append(dict(artifact="artifacts/good.py", metric="loss"))
    backend.files["work/artifacts/result.json"] = e.encoded(value)
    backend.files["work/artifacts/regressor.py"] = failure
    backend.files["work/artifacts/good.py"] = b"good candidate\n"
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["metrics"] == value["metrics"]
    assert completed["result"]["candidates"] == [dict(artifact="artifacts/good.py", metric="loss")]
    assert any(row["code"] == code for row in completed["result"]["diagnostics"])
    assert e.record_observation(config, adapter, prepared.name)["status"] == "known_success"
    assert "private" not in json.dumps(adapter.public_result(completed))


@pytest.mark.parametrize("result_file", [b'{"version":1', FileInvalid("private")])
def test_invalid_optional_result_keeps_known_native_completion(tmp_path, registered, result_file):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.files["work/artifacts/result.json"] = result_file
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success" and completed["result"]["status"] == "invalid"
    assert completed["result"]["metrics"] == []
    assert completed["result"].get("candidates", []) == []
    assert e.record_observation(config, adapter, prepared.name)["status"] == "known_success"


@pytest.mark.parametrize("path", ["../../control/identity.json", "artifacts/good.py/child",
    "artifacts/good.py\nother", "artifacts/C:other", "artifacts/bad\x85", "artifacts/a/" + "x" * 255])
def test_unsafe_or_conflicting_output_paths_complete_with_diagnostics(tmp_path, registered, path):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    value = dict(version=1, metrics=[dict(name="loss", value=1)],
        outputs=[dict(path="artifacts/good.py"), dict(path=path)],
        candidates=[dict(artifact="artifacts/good.py"), dict(artifact=path)])
    backend.files["work/artifacts/result.json"] = e.encoded(value)
    backend.files["work/artifacts/good.py"] = b"valid\n"
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["candidates"] == [dict(artifact="artifacts/good.py")]
    assert any(row["code"].startswith("declared_output_path_") for row in completed["result"]["diagnostics"])
    assert (prepared.name, "work/" + path) not in backend.reads
    assert e.record_observation(config, adapter, prepared.name)["status"] == "known_success"


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
def test_collection_respects_volume_names_and_retries_only_original_outputs(tmp_path, registered, executor):
    # Measure the actual volume, including case-sensitive APFS and Linux.
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "A").touch()
    (probe / "é").touch()
    folds_case = (probe / "a").exists()
    folds_unicode = (probe / "e\u0301").exists()
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, executor=executor)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    names = ["A.csv", "a.csv", "RESULT.JSON", "Tree/first", "tree", "File", "file/child",
        "D/x", "d/y", "D/z", "é", "e\u0301", "tail"]
    conflicts = {"a.csv", "RESULT.JSON", "tree", "file/child", "d/y"} if folds_case else set()
    if folds_unicode:
        conflicts.add("e\u0301")
    for name in names:
        backend.files["work/artifacts/" + name] = name.encode()
    backend.files["work/artifacts/result.json"] = e.encoded(dict(version=1, metrics=[],
        outputs=[dict(path="artifacts/" + name) for name in names],
        candidates=[dict(artifact="artifacts/" + name) for name in names]))
    backend.terminal(prepared.name, "failed")

    def interrupt(relative):
        if relative == "work/artifacts/A.csv":
            backend.after_read = None
            raise BackendError("interrupted after sealing the first file")
    backend.after_read = interrupt
    interrupted = adapter.result(prepared.name)
    assert interrupted["native_state"] == "failed" and interrupted["returncode"] == -15
    assert interrupted["status"] == "unknown"
    retained = [name for name in names if name not in conflicts]
    assert len(adapter.collect_original(prepared.name)) == 3 + len(retained)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_failed" and completed["returncode"] == -15
    assert [row["name"] for row in completed["outputs"]] == ["result.json", *retained]
    for row in completed["outputs"]:
        assert Path(row["path"]).read_bytes() == backend.files["work/artifacts/" + row["name"]]
    assert completed["result"]["candidates"] == [dict(artifact="artifacts/" + name) for name in retained]
    assert {row["field"] for row in completed["result"].get("diagnostics", [])
        if row["code"] == "declared_output_path_conflict"} == {f"outputs[{names.index(name)}]" for name in conflicts}
    assert backend.reads == [(prepared.name, path) for path in ["control/stdout.raw", "control/stderr.raw",
        "work/artifacts/result.json", *("work/artifacts/" + name for name in retained)]]
    assert len(backend.launches) == 1


def test_collection_keeps_other_outputs_after_host_path_limit(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    # Valid container components, but the destination prefix puts this
    # near-4096-byte name beyond both Linux and macOS path limits.
    long_name = "shared/tail/" + "/".join(["x" * 253] * 16)
    # Only the failed declaration's new directories may be discarded.
    retained = ["shared/first", "shared/tail", "shared/last"]
    for name in retained:
        backend.files["work/artifacts/" + name] = name.encode()
    backend.files["work/artifacts/result.json"] = e.encoded(dict(version=1, metrics=[],
        outputs=[dict(path="artifacts/" + name) for name in (retained[0], long_name, *retained[1:])]))
    backend.terminal(prepared.name, "failed")
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_failed"
    assert [row["name"] for row in completed["outputs"]] == ["result.json", *retained]
    assert any(item["code"] == "declared_output_path_invalid" and item["field"] == "outputs[1]"
               for item in completed["result"]["diagnostics"])


def test_cli_only_collection_reserves_missing_result_name_on_retry(tmp_path, registered):
    (tmp_path / "result.json").touch()
    aliases_result = (tmp_path / "RESULT.JSON").exists()
    declaration = dict(version=1, metrics=[], outputs=[
        dict(path="artifacts/RESULT.JSON"), dict(path="artifacts/good")])
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        command_options=dict(result_declaration=declaration))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    del backend.files["work/artifacts/result.json"]
    backend.files["work/artifacts/RESULT.JSON"] = b"ordinary container file"
    backend.files["work/artifacts/good"] = b"good"
    backend.terminal(prepared.name)

    def interrupt(relative):
        if relative == "work/artifacts/good":
            backend.after_read = None
            raise BackendError("interrupted after the CLI outputs")
    backend.after_read = interrupt
    assert adapter.result(prepared.name)["status"] == "unknown"
    adapter.collect_original(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    expected = ["good"] if aliases_result else ["RESULT.JSON", "good"]
    assert [row["name"] for row in completed["outputs"]] == expected
    assert backend.reads.count((prepared.name, "work/artifacts/RESULT.JSON")) == int(not aliases_result)
    assert len(backend.launches) == 1


def test_missing_nested_output_then_parent_file_is_a_completed_author_conflict(tmp_path, registered):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.files["work/artifacts/result.json"] = e.encoded(dict(version=1,
        metrics=[dict(name="loss", value=1)],
        outputs=[dict(path="artifacts/a/b"), dict(path="artifacts/a")],
        candidates=[dict(artifact="artifacts/a")]))
    backend.files["work/artifacts/a"] = b"ordinary native parent file\n"
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["metrics"] == [dict(name="loss", value=1)]
    assert completed["result"]["candidates"] == []
    codes = {row["code"] for row in completed["result"]["diagnostics"]}
    assert {"declared_output_missing", "declared_output_path_conflict"} <= codes
    assert (prepared.name, "work/artifacts/a") not in backend.reads
    assert e.record_observation(config, adapter, prepared.name)["status"] == "known_success"


@pytest.mark.parametrize("collection_seconds,trial_seconds,bound", [(120, 30, 30), (1, 60, 1)])
def test_transfer_receives_remaining_collection_and_original_trial_budget(tmp_path, registered,
        collection_seconds, trial_seconds, bound):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(collection_seconds=collection_seconds, deadline_epoch=time.time() + trial_seconds))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    assert adapter.result(prepared.name)["status"] == "known_success"
    assert len(backend.timeouts) == 4
    assert all(0 < seconds <= bound for seconds in backend.timeouts)


def test_failed_query_cannot_preserve_a_changed_terminal_claim(tmp_path, registered, monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import worker_execution_bridge as bridge

    config, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(max_seconds=30))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    e.record_observation(config, adapter, prepared.name)
    failure = e._accepted_failure(config, prepared.name, OSError('query failed'), 'query')
    assert failure['state'] == 'known_success'
    monkeypatch.setattr(bridge, '_execute', lambda *_: dict(code=3, result=failure))
    server = SimpleNamespace(configuration=config, observational_status=True)
    args = ['query', '--call-id=' + prepared.name]
    assert bridge._observe(server, args)['result']['state'] == failure['state']
    # Simulate a receipt changing between the provider failure and host verification.
    receipt = adapter.records.directory(prepared.name) / 'execution-observation.json'
    receipt.unlink()
    receipt.write_bytes(b'{')
    rejected = bridge._observe(server, args)['result']
    assert rejected['status'] == 'integrity_error' and 'state' not in rejected


@pytest.mark.parametrize('operation', ['record', 'reconcile'])
def test_common_observation_preserves_separate_original_collection_window(
        tmp_path, registered, monkeypatch, operation):
    config, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(max_seconds=1, collection_seconds=120))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    if operation == 'reconcile':
        assert e.record_observation(config, adapter, prepared.name)['status'] == 'known_success'
    elapsed = [time.monotonic()]
    monkeypatch.setattr('scidiscovery.research_loop.storage_policy.time.monotonic', lambda: elapsed[0])
    saved_observation = e._saved_observation
    def advance(config, adapter, call_id, path, *, operation_context, verify_files):
        elapsed[0] += 2
        assert operation_context.remaining_seconds() > 100
        return saved_observation(config, adapter, call_id, path,
            operation_context=operation_context, verify_files=verify_files)
    monkeypatch.setattr(e, '_saved_observation', advance)
    observe = e.record_observation if operation == 'record' else e.reconcile_saved_observation
    assert observe(config, adapter, prepared.name)['status'] == 'known_success'
    assert len(backend.launches) == 1


def test_collection_operation_window_preserves_generic_execution_fallback():
    assert e.collection_operation_seconds(dict(max_seconds=9)) == 9
    assert e.collection_operation_seconds(dict(max_seconds=9, collection_seconds=120)) == 120


def test_terminal_collection_uses_total_window_after_research_cutoff(tmp_path, registered):
    research = dict(boot_id=host_clock.boot_id(),
        at_boottime=host_clock.boottime() - 1)
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(research_deadline=research, deadline_epoch=time.time() + 30))
    # Retained native terminal evidence may be collected after research ends;
    # the frozen total deadline remains the collection bound.
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    assert adapter.result(prepared.name)['status'] == 'known_success'
    assert len(backend.reads) == 4
    assert all(0 < seconds <= 30 for seconds in backend.timeouts)


def test_total_deadline_prevents_publication_after_already_sealed_transfers(tmp_path, registered, monkeypatch):
    total = time.time() + 30
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(deadline_epoch=total))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    parse = __import__('scidiscovery.research_loop.local_experiments', fromlist=['LocalExecution']).LocalExecution.parse_result
    clock = [total - 20]
    monkeypatch.setattr('harbor_execution.experiments.time.time', lambda: clock[0])
    def parse_after_total(value, outputs):
        parsed = parse(value, outputs)
        clock[0] = total + 1
        return parsed
    monkeypatch.setattr('harbor_execution.experiments.LocalExecution.parse_result', parse_after_total)
    result = adapter.result(prepared.name)
    directory = adapter.records.directory(prepared.name)
    assert result['status'] == 'unknown' and result['native_state'] == 'succeeded'
    assert len(backend.reads) == 4
    assert not (directory / 'collected.json').exists()
    assert not (directory / 'completed.json').exists()
    # A retry may reuse sealed bytes within the original total window. A saved
    # completion then remains available read-only after that window closes.
    clock[0] = total - 10
    monkeypatch.setattr('harbor_execution.experiments.LocalExecution.parse_result', parse)
    assert len(adapter.collect_original(prepared.name)) == 4
    completed = adapter.result(prepared.name)
    clock[0] = total + 1
    assert adapter.result(prepared.name) == completed
    assert len(backend.reads) == 4


@pytest.mark.parametrize('epoch_slew', [-86400., 86400.])
@pytest.mark.parametrize('expire_at_publication', [False, True])
def test_boot_total_collection_ignores_epoch_slew_and_stops_publication_at_original_cutoff(
        tmp_path, registered, monkeypatch, epoch_slew, expire_at_publication):
    epoch = time.time()
    native = host_clock.boottime()
    boot_id = host_clock.boot_id()
    total = dict(boot_id=boot_id, at_boottime=native + 20)
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(deadline_epoch=epoch + 30, collection_deadline=total,
            research_deadline=dict(boot_id=boot_id, at_boottime=native - 1)))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    clock = [native]
    monkeypatch.setattr('harbor_execution.experiments.time.time', lambda: epoch + epoch_slew)
    monkeypatch.setattr(host_clock, "boottime", lambda: clock[0])
    if expire_at_publication:
        parse = __import__('scidiscovery.research_loop.local_experiments', fromlist=['LocalExecution']).LocalExecution.parse_result
        def parse_at_cutoff(value, outputs):
            result = parse(value, outputs)
            clock[0] = total['at_boottime'] + 1
            return result
        monkeypatch.setattr('harbor_execution.experiments.LocalExecution.parse_result', parse_at_cutoff)
    result = adapter.result(prepared.name)
    directory = adapter.records.directory(prepared.name)
    assert len(backend.reads) == 4
    assert all(0 < seconds <= 20 for seconds in backend.timeouts)
    if expire_at_publication:
        assert result['status'] == 'unknown' and result['native_state'] == 'succeeded'
        assert not (directory / 'collected.json').exists()
        assert not (directory / 'completed.json').exists()
        with pytest.raises(e.UnsupportedExecution):
            adapter.collect_original(prepared.name)
    else:
        assert result['status'] == 'known_success'
        original = (directory / 'completed.json').read_bytes()
        clock[0] = total['at_boottime'] + 1
        assert adapter.result(prepared.name) == result
        assert len(adapter.collect_original(prepared.name)) == 4
        assert (directory / 'completed.json').read_bytes() == original
    assert len(backend.reads) == 4 and len(backend.launches) == 1


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
@pytest.mark.parametrize("failure", ["upload", "candidate_changed", "candidate_missing", "shell_stage"])
def test_upload_failure_seals_only_the_claimed_call_without_launch(tmp_path, registered, monkeypatch, executor, failure):
    from functools import partial
    import hashlib
    config, adapter, _, prepared, accepted = case(tmp_path, registered, executor=executor)
    adapter.backend = adapter._make_backend(adapter.config)
    if failure == "shell_stage":
        from docker_execution import docker_backend
        def failed_stage(*args, **kwargs):
            raise OSError(28, "private-original")
        monkeypatch.setattr(docker_backend.tempfile, "NamedTemporaryFile", failed_stage)
        adapter.backend.runner_mode = "shell"
    elif failure != "upload":
        candidate = tmp_path / "private-original"
        binding = dict(reference="artifact/selected.txt", path=str(candidate),
            size_bytes=5, sha256=hashlib.sha256(b"prior").hexdigest())
        if failure == "candidate_changed":
            candidate.write_bytes(b"other")
        # Inject only the reviewed-file binding at the transport boundary.
        monkeypatch.setattr(adapter.backend, "launch", partial(adapter.backend.launch,
            scoped_selection=True, review_probe_candidate=binding))
    commands = []
    def transport(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            data = e.encoded(dict(Id=CONTAINER, State=dict(Running=True)))
        elif "cp" in command:
            if failure == "upload":
                return SimpleNamespace(returncode=17, stdout=b"", stderr=b"private " + CONTAINER.encode())
            data = b""
        else:
            assert any(part.startswith('{"call_id":') for part in command)
            data = e.encoded(dict(created=True))
        return SimpleNamespace(returncode=0, stdout=data, stderr=b"")
    monkeypatch.setattr(adapter.backend, "_transport", transport)
    call = prepared.name
    assert dispatch(adapter, prepared, accepted) == (call, "failed")
    assert adapter.submit(prepared) == (call, "failed")
    terminal = json.loads((adapter.records.directory(call) / "terminal.json").read_bytes())
    assert terminal["launch_sent"] is False and terminal["returncode"] is None
    assert terminal["reason"] == "transfer_before_launch"
    observed = e.record_observation(config, adapter, call)
    assert observed["status"] == "known_failed"
    diagnostic = observed["public_result"]["public_error"]["diagnostic"]
    assert CONTAINER not in diagnostic and "private-original" not in diagnostic
    assert {"upload": "17", "shell_stage": "errno=28", "candidate_missing": "FileNotFoundError",
        "candidate_changed": "candidate bytes changed"}[failure] in diagnostic
    assert len(commands) == (3 if failure in {"upload", "shell_stage"} else 4)


def test_download_slot_is_private_and_recovered_by_its_original_writer(tmp_path, registered, monkeypatch):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    call = prepared.name
    backend.terminal(call)
    adapter.status(call)
    directory = adapter.records.directory(call)
    partial = directory / ".docker-transfer.pending"
    partial.write_bytes(b"interrupted transfer")
    public = directory / "outputs"
    public.mkdir()
    neighbor = public / ".scid-fetch-user.partial"
    neighbor.write_bytes(b"author")
    scientific_files(backend)
    adapter.backend = type(adapter)(adapter.config, frozen_interface=adapter.frozen_interface).backend
    def transport(command, **kwargs):
        if "inspect" in command:
            data = e.encoded(dict(Id=CONTAINER, State=dict(Running=True)))
        else:
            data = b""
            assert partial.is_file() and partial.stat().st_size == 0
            assert not any(path.name.startswith(".scid-fetch-") and path != neighbor for path in public.iterdir())
            payload = backend.files[command[-1]]
            kwargs["sink"](str(len(payload)).encode() + b"\n" + payload)
        return SimpleNamespace(returncode=0, stdout=data, stderr=b"")
    monkeypatch.setattr(adapter.backend, "_transport", transport)
    assert adapter.result(call)["status"] == "known_success"
    assert not partial.exists() and neighbor.read_bytes() == b"author"
    assert len(backend.launches) == 1


def test_recovery_adopts_atomic_final_after_interrupted_collection(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    def interrupted(relative):
        backend.after_read = None
        raise BackendError("host response lost after atomic transfer")
    backend.after_read = interrupted
    result = adapter.result(prepared.name)
    assert result["status"] == "unknown"
    assert "host response lost after atomic transfer" in result["public_error"]["diagnostic"]
    assert result["public_error"]["code"] == "BackendError"
    assert result["native_state"] == "succeeded" and result["returncode"] == 0
    retained = adapter.result(prepared.name)
    assert retained["public_error"] == result["public_error"]
    assert adapter.status(prepared.name) == "succeeded"
    adapter.collect_original(prepared.name)
    assert adapter.result(prepared.name)["status"] == "known_success"
    assert backend.reads.count((prepared.name, "control/stdout.raw")) == 1
    assert len(backend.launches) == 1


def test_recovery_after_collection_receipt_before_completion(tmp_path, registered, monkeypatch):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    publish = adapter.records.publish
    def interrupted(call_id, filename, value):
        if filename == "completed.json":
            monkeypatch.setattr(adapter.records, "publish", publish)
            raise InterruptedError("host publication interrupted")
        return publish(call_id, filename, value)
    monkeypatch.setattr(adapter.records, "publish", interrupted)
    with pytest.raises(InterruptedError):
        adapter.result(prepared.name)
    reads = list(backend.reads)
    assert (adapter.records.directory(prepared.name) / "collected.json").exists()
    assert adapter.result(prepared.name)["status"] == "known_success"
    assert backend.reads == reads and len(backend.launches) == 1


def test_collection_writer_and_cancel_terminal_races(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.terminal(prepared.name)
    observed = []
    def during_transfer(relative):
        if not observed:
            observed.append(adapter.result(prepared.name))
            assert not (adapter.records.directory(prepared.name) / "completed.json").exists()
    backend.on_read = during_transfer
    assert adapter.result(prepared.name)["status"] == "known_success"
    assert observed[0]["status"] == "unknown"
    assert adapter.cancel_original(prepared.name) == "succeeded"
    assert backend.cancels == []


def test_cancelled_native_state_and_private_target_mismatch(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    assert adapter.cancel_original(prepared.name) == "cancelled"
    result = adapter.result(prepared.name)
    assert result["status"] == "known_failed" and result["native_state"] == "cancelled"
    assert adapter.status(prepared.name) == "cancelled"
    directory = adapter.records.directory(prepared.name)
    intent = json.loads(e.read(directory / "harbor-dispatch.json"))
    intent["target"]["container_id"] = "b" * 64
    (directory / "harbor-dispatch.json").unlink()  # Deliberate test-only control corruption.
    e.write(directory / "harbor-dispatch.json", intent)
    with pytest.raises(e.IntegrityError, match="dispatch intent"):
        adapter.lookup_submission(prepared)


def test_success_that_races_cancel_keeps_original_success(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    def finished_before_signal(call_id):
        backend.terminal(call_id)
        return backend.state(call_id)
    backend.on_cancel = finished_before_signal
    assert adapter.cancel_original(prepared.name) == "succeeded"
    assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert backend.cancels == [prepared.name]


def test_real_logs_required_and_missing_result_is_explicit(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    backend.terminal(prepared.name)
    backend.files["control/stdout.raw"] = b""
    assert adapter.result(prepared.name)["status"] == "unknown"
    assert not (adapter.records.directory(prepared.name) / "completed.json").exists()
    backend.files["control/stderr.raw"] = b""
    adapter.collect_original(prepared.name)
    result = adapter.result(prepared.name)
    assert result["status"] == "known_success" and result["result"]["status"] == "missing"
    assert len(result["proofs"]) == 5
    assert adapter.collect_original(prepared.name)


def test_legacy_byte_limits_do_not_reject_logs_result_or_declared_artifact(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(
        max_log_bytes=1, max_file_bytes=1, max_total_bytes=1, max_result_bytes=1))
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.files["control/stderr.raw"] = b"complete stderr\n"
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["status"] == "available"
    assert completed["result"]["candidates"]
    for item in [*completed["proofs"], *completed["outputs"]]:
        relative = {"stdout.raw": "control/stdout.raw", "stderr.raw": "control/stderr.raw"}.get(
            Path(item["path"]).name, "work/artifacts/" + Path(item["path"]).name)
        if relative in backend.files:
            assert Path(item["path"]).read_bytes() == backend.files[relative]
    reads = list(backend.reads)
    assert adapter.result(prepared.name) == completed and backend.reads == reads
    assert len(backend.launches) == 1


def test_changed_original_keeps_same_call_unresolved_without_relaunch(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    backend.files["work/artifacts/regressor.py"] = FileChanged("private original mutation")
    backend.terminal(prepared.name)
    assert adapter.result(prepared.name)["status"] == "unknown"
    assert adapter.status(prepared.name) == "succeeded"
    assert adapter.submit(prepared) == (prepared.name, "succeeded")
    assert len(backend.launches) == 1
    backend.files["work/artifacts/regressor.py"] = b"stable original\n"
    assert adapter.collect_original(prepared.name)
    assert adapter.result(prepared.name)["status"] == "known_success"
    assert len(backend.launches) == 1


def test_compact_result_declaration_bound_keeps_complete_original_and_known_execution(
        tmp_path, registered, monkeypatch):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered)
    dispatch(adapter, prepared, accepted)
    scientific_files(backend)
    original = backend.files["work/artifacts/result.json"]
    monkeypatch.setattr("docker_execution.experiments._RESULT_DECLARATION_BYTES", 16)
    backend.terminal(prepared.name)
    completed = adapter.result(prepared.name)
    assert completed["status"] == "known_success"
    assert completed["result"]["status"] == "unavailable"
    assert completed["result"]["diagnostic"] == "result_declaration_document_bound"
    retained = next(item for item in completed["outputs"] if item["name"] == "result.json")
    assert Path(retained["path"]).read_bytes() == original
    assert len(adapter.collect_original(prepared.name)) == 3
    assert len(backend.launches) == 1


@pytest.mark.parametrize("measured", [True, False])
def test_terminal_registration_waits_for_container_measurements_and_keeps_script_status(
        tmp_path, registered, monkeypatch, capsys, measured):
    declaration = e._build_cli_result_declaration(registers=["artifacts/regressor.py"],
        retains=[], metrics=[], label=None, candidate_metric="loss")
    config, adapter, backend, prepared, accepted = case(tmp_path, registered,
        command_options=dict(result_declaration=declaration))
    dispatch(adapter, prepared, accepted)
    config_path = tmp_path / "cli-config.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda config: backend)

    def call(command):
        code = e.main(["--config", str(config_path), command, "--call-id", prepared.name])
        return code, json.loads(capsys.readouterr().out)

    code, pending = call("query")
    assert code == 0 and "registration" not in pending
    scientific_files(backend)
    backend.files["work/artifacts/result.json"] = e.encoded(dict(version=1, outputs=[],
        metrics=[dict(name="loss", value=0.25)] if measured else []))
    backend.terminal(prepared.name)
    code, queried = call("query")
    assert code == 0 and queried["registration"]["terminal_data"] == "unavailable"
    assert not backend.reads
    code, outcome = call("collect")
    assert outcome["execution_status"] == "known_success"
    assert code == 0
    assert outcome["registration"]["status"] == ("complete" if measured else "incomplete")
    assert len(outcome["candidate_ids"]) == int(measured)
    completed = adapter.result(prepared.name)
    if measured:
        assert completed["result"]["candidates"][0]["metric"] == "loss"
    assert len(backend.launches) == 1


def _research_container_config(tmp_path, executor):
    from docker_execution.config import configure as docker_configure
    configure_backend = configure if executor == "harbor_execution:experiment" else docker_configure
    scope = dict(step=1, role="W", job_ref=dict(path=str(tmp_path / "job.json")),
        execution_key=dict(path=str(tmp_path / "intent.json")), mechanism_ref=None,
        handoff_protocol=protocol.CURRENT)
    return e.freeze(dict(
        configure_backend(dict(container_id=CONTAINER, container_root="/tmp/scid-trial"), None, binding="experiment"),
        record_dir=str(tmp_path / "records"), scope=scope,
        admission=dict(version=1, mode="hard"),
        research_strategy_version=3, worker_research_goal_id="container-fixture", breadth=None,
    ), executor)


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
def test_container_run_invalid_command_options_with_declare_preserves_research(
        tmp_path, registered, monkeypatch, capsys, executor):
    config = _research_container_config(tmp_path, executor)
    config_path = tmp_path / "cli-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    script = code_dir / "run.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    exp_dir = tmp_path / "experiments/x"
    exp_dir.mkdir(parents=True)

    assert e.main(["--config", str(config_path), "research-declare", "--declare", "base", "--question", "Baseline?"]) == 0
    capsys.readouterr()
    record_dir = Path(config["record_dir"])
    before = (record_dir / "research.json").read_bytes()

    backend = FakeBackend()
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda cfg: backend)
    monkeypatch.setattr("docker_execution.experiments.DockerBackend", lambda cfg: backend)

    code = e.main([
        "--config", str(config_path), "run",
        "--declare", "m1", "--question", "q",
        "--script", str(script),
        "--experiment-dir", str(exp_dir),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "caller_error" and payload["accepted"] is False
    assert "--experiment-dir" in payload["note"]
    assert (record_dir / "research.json").read_bytes() == before
    assert not (record_dir / "research/000002.json").exists()
    assert backend.launches == []
    assert e.Records(config).calls() == []

    # A valid run after the rejected option commits the declaration before external preparation.
    valid_code = e.main([
        "--config", str(config_path), "run",
        "--declare", "m1", "--question", "q",
        "--script", str(script),
    ])
    valid_payload = json.loads(capsys.readouterr().out)
    assert valid_code == 2 and valid_payload["status"] in {"submitted", "running"}
    assert len(backend.launches) == 1
    pointer = json.loads((record_dir / "research.json").read_text(encoding="utf-8"))
    assert pointer["revision"] == 2
    assert "w001.m1" in json.loads(Path(pointer["original_ref"]["path"]).read_text(encoding="utf-8"))["mechanisms"]


@pytest.mark.parametrize("executor", ["docker_execution:experiment", "harbor_execution:experiment"])
def test_container_run_failed_code_capture_with_declare_preserves_research(
        tmp_path, registered, monkeypatch, capsys, executor):
    from scidiscovery.research_loop import code_versions, experiment_client, shared_input_views
    config = _research_container_config(tmp_path, executor)
    config_path = tmp_path / "cli-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    script = code_dir / "run.py"
    script.write_text("print('ok')\n", encoding="utf-8")

    assert e.main(["--config", str(config_path), "research-declare", "--declare", "base", "--question", "Baseline?"]) == 0
    capsys.readouterr()
    record_dir = Path(config["record_dir"])
    before = (record_dir / "research.json").read_bytes()

    backend = FakeBackend()
    monkeypatch.setattr("harbor_execution.experiments.DockerBackend", lambda cfg: backend)
    monkeypatch.setattr("docker_execution.experiments.DockerBackend", lambda cfg: backend)
    monkeypatch.setattr(experiment_client, "load_client_facts",
        lambda cfg: dict(root=tmp_path, work=tmp_path, job=dict(step=1, role="W")))
    monkeypatch.setattr(experiment_client, "_observe_code_path", lambda path, *, facts: Path(path).absolute())
    monkeypatch.setattr(experiment_client, "_observe_input_reference", lambda cfg, path, *, facts: e.proof(path))
    monkeypatch.setattr(experiment_client, "_observe_payload_path", lambda cfg, path, *, facts: Path(path).absolute())
    monkeypatch.setattr(experiment_client, "_observe_code_selection",
        lambda cfg, logical, *, resolved, experiment_directory, code_directory=None, debug_probe=False, facts: dict(
            selection="directory", code_root=code_dir, entry="run.py"))
    monkeypatch.setattr(shared_input_views, "dynamic_root", lambda *args, **kwargs: None)
    monkeypatch.setattr(e, "_require_new_execution", lambda *args, **kwargs: None)
    def fail_capture(*args, **kwargs):
        raise ValueError("simulated capture failure")
    monkeypatch.setattr(code_versions, "capture", fail_capture)

    code = e.main([
        "--config", str(config_path), "run",
        "--declare", "m1", "--question", "q",
        "--script", str(script),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "caller_error" and payload["accepted"] is False
    assert (record_dir / "research.json").read_bytes() == before
    assert not (record_dir / "research/000002.json").exists()
    assert backend.launches == []
    assert e.Records(config).calls() == []
