"""Real private SQLite tickets with mechanical Harbor and Docker transports."""
import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from docker_execution import pool_client
from scidiscovery.research_loop import experiments as e, shared_input_views
from test_harbor_agent import entry, TEMPLATE  # noqa: F401
from test_provider import BackendError, CONTAINER, case, dispatch, registered  # noqa: F401


LIMITS = dict(memory_bytes=4096 * 2**20, nano_cpus=1500000000)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "private #1.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE tasks(name TEXT PRIMARY KEY, container_id TEXT, wait_seconds REAL NOT NULL,
                           memory_mb INTEGER, cpus REAL);
        INSERT INTO tasks VALUES('task',NULL,5,4096,1.5);
        CREATE TABLE tickets(task TEXT, call_id TEXT UNIQUE, state TEXT, requested REAL, granted REAL,
                             finished REAL, client_seen REAL, scheduler_seen REAL);
    """)
    try:
        yield path, db
    finally:
        db.close()


def test_agent_registers_once_and_strips_private_environment(entry, tmp_path, database, monkeypatch):
    path, db = database
    monkeypatch.setenv("SCIBRANCH_HOLDOUT_POOL", str(path))
    monkeypatch.setenv("SCIBRANCH_HOLDOUT_TASK", "task")
    monkeypatch.setattr(entry, "bind_main_container", AsyncMock(return_value=dict(container_id=CONTAINER, **LIMITS)))
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path, config_template=TEMPLATE)
    asyncio.run(agent.setup(object()))
    assert not any(key.startswith("SCIBRANCH_HOLDOUT_") for key in agent._host_env)
    assert db.execute("SELECT container_id FROM tasks").fetchone() == (CONTAINER,)
    binding = json.loads((agent.private_root / "holdout-pool.json").read_text())
    assert binding["instance"] == str(agent.private_root / "instance")
    assert binding["database"] == str(path)
    with pytest.raises(ValueError, match="already bound"):
        pool_client.register(tmp_path, "b"*64, path, "task", **LIMITS)


def test_missing_config_or_database_cannot_enable_or_bypass_gate(tmp_path):
    with pytest.raises(ValueError):
        pool_client.consume_environment({"SCIBRANCH_HOLDOUT_TASK": "task"})
    path = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    assert not path.exists()
    gate = pool_client.Admission(dict(container_id=CONTAINER))
    with gate.reserve(tmp_path / "instance", "test") as refusal:
        assert refusal["status"] == "known_not_started" and refusal["accepted"] is False
        assert str(tmp_path) not in refusal["note"]


def clock(monkeypatch, db, *, elapsed=.5):
    now = [1.]
    def grant(_):
        with db:
            db.execute("UPDATE tickets SET state='granted', granted=? WHERE state='queued'", (now[0],))
        now[0] += elapsed
    monkeypatch.setattr(pool_client, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0], sleep=grant))
    return now


@pytest.mark.parametrize("debug", [False, True])
def test_grant_precedes_even_probe_preparation_and_refusal_releases(
        debug, tmp_path, database, registered, monkeypatch):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    config, adapter, backend, prepared, _ = case(tmp_path, registered, dict(holdout_pool=True))
    clock(monkeypatch, db)
    monkeypatch.setattr(shared_input_views, "dynamic_root", lambda *args: None)
    monkeypatch.setattr(e, "_original_dispatch_state", lambda *args, **kwargs:
        (adapter, adapter.lifecycle_capabilities(), [prepared.name]))
    def prepare(*args, reserved_identity, **kwargs):
        reserved_call_id = reserved_identity[0]
        assert reserved_call_id.startswith("probe-0001-" if debug else "0002-")
        assert db.execute("SELECT call_id,state FROM tickets").fetchone() == (reserved_call_id, "running")
        raise e.CallerError("input refused")
    monkeypatch.setattr(e, "_prepare_descriptor", prepare)
    with pytest.raises(e.CallerError):
        e._dispatch_descriptor(config, prepared, client_facts=dict(root=tmp_path / "instance", job={}),
            debug_probe=debug)
    assert db.execute("SELECT state FROM tickets").fetchone() == ("cancelled",)
    assert not backend.launches


@pytest.mark.parametrize("boundary", ["cancel", "budget", "lost_scheduler"])
def test_wait_ends_before_acceptance_without_replaying_or_holding_locks(
        boundary, tmp_path, database, registered, monkeypatch):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    config, adapter, backend, prepared, _ = case(tmp_path, registered, dict(holdout_pool=True, deadline_epoch=None))
    monkeypatch.setattr(shared_input_views, "dynamic_root", lambda *args: None)
    monkeypatch.setattr(e, "_original_dispatch_state", lambda *args, **kwargs:
        (adapter, adapter.lifecycle_capabilities(), [prepared.name]))
    now = [100.]
    def wait(_):
        now[0] += 1
        assert now[0] <= 116
        with e.Records(config)._preparation_lease():
            assert db.execute("SELECT state FROM tickets").fetchall() == [("queued",)]
    monkeypatch.setattr(pool_client, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=wait))
    monkeypatch.setattr(pool_client.host_clock, "boottime", lambda: now[0])
    with e.admission_window(cancelled=lambda: boundary == "cancel" and now[0] >= 108,
                            cutoff=108 if boundary == "budget" else 200):
        result = e._dispatch_descriptor(config, prepared, client_facts=dict(root=tmp_path/"instance",job={}))
    assert result["status"] == "known_not_started" and result["accepted"] is False
    assert {"cancel":"cancelled", "budget":"deadline", "lost_scheduler":"stopped responding"}[boundary] in result["note"]
    assert db.execute("SELECT state,finished FROM tickets").fetchall() == [
        ("cancelled", 115 if boundary == "lost_scheduler" else 108)]
    assert not backend.launches


def test_dispatch_lease_cannot_bypass_admission(tmp_path, registered):
    _, adapter, backend, prepared, accepted = case(tmp_path, registered, dict(holdout_pool=True))
    with pytest.raises(e.UnsupportedExecution, match="grant"):
        dispatch(adapter, prepared, accepted)
    assert not backend.launches


@pytest.mark.parametrize('stop', ['cancel', 'deadline'])
def test_bridge_ends_after_grant_before_publication(tmp_path, database, registered, monkeypatch, stop):
    from scidiscovery.research_loop import budget, experiment_client, worker_execution_bridge as bridge
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, 'task', **LIMITS)
    config, adapter, backend, payload, _ = case(tmp_path, registered, dict(holdout_pool=True))
    adapter._pool._bind(tmp_path/'instance')
    now = clock(monkeypatch, db)
    server = SimpleNamespace(work=tmp_path, record=tmp_path, stop=threading.Event(),
                             launch=bridge.remote_only, environment={}, config_path=tmp_path/'config.json')
    monkeypatch.setattr(bridge, '_configuration', lambda server: config)
    monkeypatch.setattr(bridge, '_arguments', lambda arguments, *args: arguments)
    monkeypatch.setattr(bridge, '_bridge_deadline', lambda *args: 100.)
    monkeypatch.setattr(budget, 'clock_stamp', lambda: dict(boot_id='fixture'))
    monkeypatch.setattr(bridge.host_clock, 'boottime', lambda: now[0])
    monkeypatch.setattr(experiment_client, 'root_for_configuration', lambda *args, **kwargs: None)
    monkeypatch.setattr(e, '_original_dispatch_state', lambda *args, **kwargs:
        (adapter, adapter.lifecycle_capabilities(), [payload.name]))
    prepare = adapter.prepare
    def stop_after_prepare(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        if stop == 'cancel':
            server.stop.set()
        else:
            now[0] = 100.
        return prepared
    monkeypatch.setattr(adapter, 'prepare', stop_after_prepare)
    def main(args):
        result = e._dispatch_descriptor(config, payload, client_facts=dict(root=None,job={}))
        print(json.dumps(result))
        return 2
    monkeypatch.setattr(e, 'main', main)
    result = bridge._execute(server, ['run'])['result']
    assert result['status'] == 'known_not_started' and result['accepted'] is False
    assert stop in result['note']
    assert db.execute("SELECT state FROM tickets").fetchall() == [('cancelled',)]
    assert [p.name for p in e.Records(config).calls()] == [payload.name]
    assert not backend.launches


def test_racing_grant_cannot_extend_deadline(tmp_path, database, monkeypatch):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    clock(monkeypatch, db)
    gate = pool_client.Admission(dict(container_id=CONTAINER, deadline_epoch=1.25))
    with gate.reserve(tmp_path / "instance", "request") as refusal:
        assert refusal["status"] == "known_not_started"
    assert db.execute("SELECT state,finished FROM tickets").fetchone() == ("cancelled", 1.5)


def test_suspended_client_cannot_claim_stale_grant_without_scheduler(tmp_path, database, monkeypatch):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    clock(monkeypatch, db, elapsed=16.)
    client = pool_client.Admission(dict(container_id=CONTAINER))
    with client.reserve(tmp_path/"instance", "original") as refusal:
        assert refusal["status"] == "known_not_started" and "grant expired" in refusal["note"]
    assert db.execute("SELECT state FROM tickets").fetchall() == [("cancelled",)]


@pytest.mark.parametrize("executor", ["harbor_execution:experiment", "docker_execution:experiment"])
def test_uncertain_original_holds_capacity_until_verified_shutdown(
        tmp_path, database, registered, monkeypatch, executor):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(holdout_pool=True, deadline_epoch=None), command_options=dict(timeout_seconds=3), executor=executor)
    now = clock(monkeypatch, db, elapsed=2.)
    monkeypatch.setattr("docker_execution.experiments.time", SimpleNamespace(time=lambda: now[0]))
    backend.lose_reply = True
    with pytest.raises(BackendError):
        with adapter.reserve_execution(tmp_path / "instance", prepared.name) as refusal:
            assert refusal is None
            dispatch(adapter, prepared, accepted)
    assert backend.launches[0][-1] == now[0] + 3
    assert db.execute("SELECT state FROM tickets").fetchone() == ("running",)
    with adapter.reserve_execution(tmp_path / "instance", "independent") as refusal:
        assert refusal is None
    assert adapter.status_details(prepared.name)["state"] == "running"
    backend.terminal(prepared.name)
    assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert dict(db.execute("SELECT call_id,state FROM tickets")) == {
        prepared.name: "finished", "independent": "cancelled"}
    assert len(backend.launches) == 1


def test_cold_terminal_release_rebinds_original_instance_only(tmp_path, database):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    with db:
        db.executemany("INSERT INTO tickets(task,call_id,state) VALUES('task',?,'running')",
                       [("original",), ("other",)])
    records = tmp_path / "instance/host-runtime/experiment-control/001/records"
    config = dict(container_id=CONTAINER, record_dir=str(records), scope=dict(step=1))
    pool_client.Admission(dict(config, container_id="b" * 64)).finished("original")
    assert dict(db.execute("SELECT call_id,state FROM tickets")) == {
        "original": "running", "other": "running"}
    pool_client.Admission(config).finished("original")
    assert dict(db.execute("SELECT call_id,state FROM tickets")) == {
        "original": "finished", "other": "running"}


@pytest.mark.parametrize('change', [dict(memory_bytes=None), dict(memory_bytes=0),
                                    dict(memory_bytes=8192 * 2**20), dict(nano_cpus=0)])
def test_mismatched_docker_limits_leave_task_unbound(tmp_path, database, change):
    path, db = database
    with pytest.raises(ValueError, match='container limits'):
        pool_client.register(tmp_path, CONTAINER, path, 'task', **(LIMITS | change))
    assert db.execute("SELECT container_id FROM tasks").fetchone() == (None,)
    assert not (tmp_path / 'holdout-pool.json').exists()


def test_saved_terminal_race_releases_without_another_status_read(
        tmp_path, database, registered, monkeypatch):
    path, db = database
    pool_client.register(tmp_path, CONTAINER, path, "task", **LIMITS)
    _, adapter, backend, prepared, accepted = case(tmp_path, registered,
        dict(holdout_pool=True, deadline_epoch=None))
    clock(monkeypatch, db)
    with adapter.reserve_execution(tmp_path / "instance", prepared.name) as refusal:
        assert refusal is None
        dispatch(adapter, prepared, accepted)
    original = adapter._load_call(prepared.name)
    backend.terminal(prepared.name)
    with monkeypatch.context() as patch:
        patch.setattr(adapter._pool, "finished", lambda call_id: None)
        assert adapter.status_details(prepared.name)["state"] == "succeeded"
    assert db.execute("SELECT state FROM tickets").fetchone() == ("running",)
    assert adapter._publish_terminal(original, dict(state="cancelled"))["state"] == "succeeded"
    assert db.execute("SELECT state FROM tickets").fetchone() == ("finished",)
    assert len(backend.launches) == 1


@pytest.mark.parametrize("provider", ["docker_execution", "harbor_execution"])
def test_pool_providers_reject_host_authority_before_call_id_can_change(provider):
    from importlib import import_module
    with pytest.raises(e.UnsupportedExecution, match="execution-resource policy"):
        import_module(provider + ".experiments").build(SimpleNamespace(execution_host_services=object()))
