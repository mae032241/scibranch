from pathlib import Path

import pytest

from scidiscovery.research_loop import accepted_prefix, access_plan, shared_input_views as views
from scidiscovery.research_loop.experiments import UnsupportedExecution


@pytest.fixture
def sources(tmp_path):
    root = tmp_path / 'instance'
    work = root / 'project/nodes/005'
    work.mkdir(parents=True)
    prefix = accepted_prefix.empty(root, dict(goal_id='fork'))
    public = root / prefix['visibility_root']['path']
    public.mkdir(parents=True)
    prefix.update(count=2, cutoff=4)
    job = dict(role='W', step=5, history=dict(prefix=prefix))
    return views.load_source_facts(root, job, work)


def test_preview_preserves_the_accepted_cut_and_exact_selection(sources):
    work, job = sources['work'], sources['job']
    prefix = job['history']['prefix']
    public = accepted_prefix.visibility(sources['root'], prefix)
    later = public / 'nodes/other/006'
    later.mkdir(parents=True)
    logical = 'inputs/parents/004/artifacts/score.csv'
    source = public / 'nodes/other/004/artifacts/score.csv'
    source.parent.mkdir(parents=True)
    source.write_text('42')
    source.with_name('sibling').write_text('private')
    job['direct_materials'] = [dict(path=logical)]
    sources['material_paths'][logical] = source
    plan = access_plan.preview(sources, code_mounts=[], workspace='workspace-write')
    prefix.update(count=3, cutoff=6)
    assert plan.history == access_plan.HistoryScope(public, 2, 4)
    assert plan.inputs == (views.InputBinding(work / logical, source, 'material'),)
    assert set(plan.write_slots) == {work / name for name in ('work','code','experiments','artifacts')}
    assert work / 'work/budget-status.json' in plan.protected
    assert work / 'work/execution-results' in plan.live_readonly
    assert not list(work.iterdir())


def test_review_read_only_has_no_history_or_write_slots(sources):
    sources['job']['formal_review'] = {'selected': True}
    plan = access_plan.preview(sources, code_mounts=[], workspace='read-only')
    assert plan.history is None and not plan.write_slots


def test_rejects_overlapping_source_and_write_slot(sources):
    sources['wake'] = [(sources['work'] / 'artifacts/a', Path('work/execution-results/a'))]
    with pytest.raises(UnsupportedExecution, match='overlaps'):
        access_plan.preview(sources, code_mounts=[], workspace='workspace-write')


def test_rejects_implicit_project_grants(sources):
    sources['job']['project'] = {'base_root': '/unrelated'}
    with pytest.raises(UnsupportedExecution, match='layout'):
        access_plan.preview(sources, code_mounts=[], workspace='workspace-write')


def test_remapped_inputs_preserve_task_relative_destinations(sources):
    work = sources['work']
    sources['target'] = Path('/task')
    name = 'inputs/global/data'
    sources['job']['global_materials'] = [dict(path=name)]
    source = sources['root'].parent / 'data'
    source.touch()
    sources['material_paths'][name] = source
    plan = access_plan.preview(sources, code_mounts=[], workspace='workspace-write')
    assert plan.inputs == (views.InputBinding(work / name, source, 'material'),)
    assert all(path.is_relative_to(work) for path in plan.write_slots)
