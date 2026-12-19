import json

import pytest

from scidiscovery.research_loop import accepted_prefix, access_plan, mac_input_view
from scidiscovery.research_loop import shared_input_views as views
from scidiscovery.research_loop.experiments import UnsupportedExecution


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def history(tmp_path):
    root = tmp_path / 'instance'
    work = root / 'project/nodes/005'
    prefix = accepted_prefix.empty(root, dict(goal_id='branch'))
    public = root / prefix['visibility_root']['path']
    members = root / accepted_prefix.MEMBERS / 'branch'
    for ordinal, (key, step) in enumerate([('parent', 2), ('branch', 4), ('branch', 6)], 1):
        origin = accepted_prefix.empty(tmp_path/key, dict(goal_id=key))['branch']
        binding = dict(step=step, origin_identity=origin)
        write(members / 'ordinals' / f'{ordinal:09d}.json', binding)
        index = f'nodes/{key}/{step:03d}/index.json'
        write(public / index, dict(step=step))
        nav = dict(path=index, size_bytes=(public / index).stat().st_size)
        write(members / key / f'{step:03d}.json', dict(binding, ordinal=ordinal,
              branch=prefix['branch'], navigation=nav))
        if step == 4:
            prefix.update(count=ordinal, cutoff=step, tip=dict(binding, navigation=nav))
    write(public / 'breadth-table.json', dict(latest=6))
    job = dict(role='W', step=5, history=dict(prefix=prefix))
    return views.load_source_facts(root, job, work)


def preview(history):
    return access_plan.preview(history, workspace='workspace-write', code_mounts=[])


def test_fork_uses_accepted_origins_and_excludes_new_publications(history):
    plan = preview(history)
    nodes = mac_input_view.history_nodes(history, plan)
    assert [n.source.relative_to(plan.history.root).as_posix() for n in nodes] == [
        'nodes/parent/002', 'nodes/branch/004']
    for node in nodes:
        assert node.destination == history['work'] / 'inputs/history' / node.source.relative_to(plan.history.root)
    assert not history['work'].exists()
    history['job']['history']['prefix'].update(count=3, cutoff=6)
    with pytest.raises(ValueError, match='scope changed'):
        mac_input_view.history_nodes(history, plan)


@pytest.mark.parametrize('change', ['ordinal', 'branch', 'navigation', 'size', 'symlink', 'tip'])
def test_rejects_changed_members_before_returning_bindings(history, change):
    plan = preview(history)
    record = history['root'] / accepted_prefix.MEMBERS / 'branch/parent/002.json'
    member = json.loads(record.read_text())
    index = plan.history.root / member['navigation']['path']
    if change == 'ordinal':
        member['ordinal'] = 2
    elif change == 'branch':
        member['branch'] = member['origin_identity']
    elif change == 'navigation':
        member['navigation']['path'] = 'nodes/branch/006/index.json'
    elif change == 'size':
        index.write_text('changed')
    elif change == 'symlink':
        index.parent.rename(index.parent.with_name('moved'))
        index.parent.symlink_to('moved')
    else:
        history['job']['history']['prefix']['tip']['step'] = 6
    write(record, member)
    with pytest.raises((ValueError, UnsupportedExecution)):
        mac_input_view.history_nodes(history, plan)


def test_review_never_inherits_the_branch(history):
    ordinary = preview(history)
    history['job']['formal_review'] = {'selected': True}
    assert mac_input_view.history_nodes(history, preview(history)) == ()
    with pytest.raises(ValueError, match='Formal review'):
        mac_input_view.history_nodes(history, ordinary)
