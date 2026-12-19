"""Real accepted jobs and public indexes, no model call or kernel sandbox."""
import sys

import pytest

from scidiscovery.research_loop import access_plan, accepted_prefix, contracts as c
from scidiscovery.research_loop import mac_input_view, shared_input_views as views
from test_history_handoff import finish, scene


@pytest.fixture
def worker(scene):
    finish(scene, 1, 'H', [], action='wait')
    job = c.build_job(scene, 2, 'W', [1])
    work = c.workspace(scene, 2)
    facts = views.load_source_facts(scene, job, work)
    return facts, access_plan.preview(facts, workspace='workspace-write', code_mounts=[])


def test_real_worker_reopens_its_own_indexes(worker):
    facts, plan = worker
    public = plan.history.root
    entity = public / 'entities/work/key-test/value.json'
    c.write(entity, {'generation': 1})
    entries = mac_input_view.prepare(facts, plan)
    base = facts['work'] / 'inputs'
    table = base / 'history/breadth-table.json'
    initial = table.read_bytes()
    assert table.samefile(public / table.name)
    assert (base / 'global/objective.md').read_text().startswith('Test a revised')
    parent = base / 'parents/001/conclusion.json'
    assert parent.samefile(facts['root'] / 'native-evidence/001/science-output.json')
    assert parent.resolve().is_relative_to(public)
    assert all(entry.source != public for entry in entries)
    c.write(public / table.name, {'generation': 2})
    c.write(entity, {'generation': 2})
    assert mac_input_view.prepare(facts, plan) == entries
    assert c.read(base / 'history/entities/work/key-test/value.json') == {'generation': 1}
    assert table.read_bytes() == initial and not table.samefile(public / table.name)


def test_unfinished_publication_cannot_supply_a_new_snapshot(worker):
    facts, plan = worker
    c.write(facts['root'] / accepted_prefix.PENDING, {})
    with pytest.raises(ValueError, match='different history prefix'):
        mac_input_view.prepare(facts, plan)


def test_rejects_wrong_public_conclusion(worker):
    facts, plan = worker
    node, = mac_input_view.history_nodes(facts, plan)
    c.write(node.source / 'scientific-original.json', {'foreign': True})
    with pytest.raises(ValueError, match='differs from its accepted original'):
        mac_input_view.prepare(facts, plan)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin registered material lookup')
def test_recovery_rebuilds_sources_and_proves_only_registered_links(worker):
    from scidiscovery.research_loop import experiment_client, experiments
    facts, plan = worker
    root, work, job = facts['root'], facts['work'], facts['job']
    mac_input_view.prepare(facts, plan)
    refreshed = views.load_source_facts(root, job, work)
    assert refreshed['material_paths'] == facts['material_paths']
    client = experiment_client.client_bindings_from_facts(root, work, job,
        material_paths=refreshed['material_paths'], material_sources={})
    for logical in ['inputs/global/objective.md', 'inputs/parents/001/conclusion.json']:
        path = work / logical
        reference = experiment_client._observe_input_reference({}, path, facts=client)
        assert reference == experiments.proof(facts['material_paths'][logical])
        source = path.readlink()
        path.unlink()
        path.symlink_to(source)
        with pytest.raises(experiments.IntegrityError):
            experiment_client._observe_input_reference({}, path, facts=client)
        path.unlink()
        with pytest.raises(experiments.IntegrityError):
            experiment_client._observe_input_reference({}, path, facts=client)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin registered material lookup')
def test_reacquire_sources_across_crash_before_ready(worker, monkeypatch):
    from scidiscovery.research_loop import atomic_files
    facts, plan = worker
    publish = atomic_files.publish_bytes
    def crash(path, *args, **kwargs):
        if path.name == 'ready':
            raise InterruptedError()
        return publish(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(atomic_files, 'publish_bytes', crash)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare(facts, plan)
    root, work, job = facts['root'], facts['work'], facts['job']
    refreshed = views.load_source_facts(root, job, work)
    mac_input_view.prepare(refreshed, plan)
    parent = work / 'inputs/parents/001/conclusion.json'
    body = parent.read_bytes()
    parent.unlink()
    parent.write_bytes(body)
    with pytest.raises(ValueError, match='link changed'):
        views.load_source_facts(root, job, work)


def test_codex_rules_follow_prepared_worker_view(worker):
    from scidiscovery.research_loop import mac_codex, native_app_server
    from pathlib import Path
    facts, plan = worker
    work = facts['work']
    binary = Path(sys.executable).resolve()
    options = dict(workspace='workspace-write', network=False, web='disabled')
    flags = mac_codex.prepare(facts, code_mounts=[], options=options, executable=binary)
    config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
    policy = config['permissions'][config['default_permissions']]
    assert policy['network'] == {'enabled': False}
    rules = policy['filesystem']
    assert rules[str(work/'work')] == 'write'
    assert rules[str(work/'code')] == 'write'
    assert rules[str(work/'work/budget-status.json')] == 'read'
    assert rules[str(work/'work/execution-results')] == 'read'
    assert rules[str(work/'.git')] == 'deny'
    assert rules[str(work/'work/.native-metadata-0.json')] == 'read'
    assert rules[str(work/'work/.turn-input')] == 'read'
    assert str(plan.history.root) not in rules and str(facts['root']) not in rules
    assert rules[str(facts['material_paths']['inputs/global/objective.md'])] == 'read'
    assert not any('native-evidence' in path for path in rules)
    assert flags == mac_codex.prepare(facts, code_mounts=[], options=options, executable=binary)


def test_codex_rejects_writable_alias(worker):
    from scidiscovery.research_loop import mac_codex
    from pathlib import Path
    facts, plan = worker
    (facts['work'] / 'artifacts/alias').hardlink_to(facts['material_paths']['inputs/global/objective.md'])
    with pytest.raises(ValueError, match='hard link'):
        mac_codex.prepare(facts, code_mounts=[], executable=Path(sys.executable).resolve(),
            options=dict(workspace='workspace-write', web='disabled', network=False))
