"""Real accepted jobs and public indexes, no model call or kernel sandbox."""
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
