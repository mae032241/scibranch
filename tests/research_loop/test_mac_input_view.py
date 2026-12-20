import json
import sys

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


@pytest.fixture
def layout(history):
    root, work = history['root'], history['work']
    base = work / 'inputs'
    (base / 'parents/004/artifacts').mkdir(parents=True)
    catalogue = base / 'delivery-candidates.json'
    write(catalogue, {})
    objective = root / 'global/objective.md'
    write(objective, 'question')
    entries = (*mac_input_view.history_nodes(history, preview(history)),
               views.InputBinding(base / 'global/objective.md', objective, 'material'),
               views.InputBinding(catalogue, catalogue, 'catalogue'),
               views.InputBinding(base / 'parents/004/conclusion.json', root / 'conclusion.json', 'material'))
    write(entries[-1].source, dict(ok=True))
    return root, work, entries


@pytest.fixture
def legacy_view(layout, history):
    root, work, entries = layout
    prefix = accepted_prefix.for_job(history['job'])
    public = preview(history).history.root
    legacy = views._binding(root, work).parent / 'mac-history'
    legacy.mkdir(parents=True)
    name = 'breadth-table.json'
    original = public / name
    saved = legacy / name
    saved.hardlink_to(original)
    write(legacy / 'index.json', dict(prefix=prefix, files={name: mac_input_view._source_id(saved)}))
    logical = work / 'inputs/history' / name
    binding = views.InputBinding(logical, saved, 'history_index')
    return root, work, entries, prefix, public, binding


@pytest.mark.parametrize('interrupted', [False, True])
def test_legacy_indexes_are_detached_only_after_retirement(legacy_view, interrupted):
    root, work, entries, prefix, public, binding = legacy_view
    logical, saved = binding.destination, binding.source
    legacy, original = saved.parent, public / saved.name
    mac_input_view.prepare_links(root, work, [*entries, binding])
    with pytest.raises(ValueError, match='hard link'):
        list(mac_input_view._frozen_indexes(root, work, prefix, public, None))
    assert logical.samefile(original)
    before = saved.read_bytes()
    if interrupted:
        (legacy.parent / 'mac-inputs/retiring').touch()
    else:
        mac_input_view.retire(root, work)
        original.unlink()
        write(original, {'generation': 2})
    write(root / accepted_prefix.PENDING, {})
    with pytest.raises(ValueError, match='Frozen history indexes changed'):
        list(mac_input_view._frozen_indexes(root, work, dict(prefix, cutoff=42), public, None))
    detached, = mac_input_view._frozen_indexes(root, work, prefix, public, None)
    assert not mac_input_view.registered(root, work)
    assert detached.source.read_bytes() == saved.read_bytes() == before
    assert not detached.source.samefile(saved)
    assert list(mac_input_view._frozen_indexes(root, work, prefix, public, None)) == [detached]


@pytest.mark.parametrize('damage', [None, 'staged', 'published'])
def test_legacy_unfinished_publication_migrates_without_ready(legacy_view, monkeypatch, damage):
    root, work, entries, prefix, public, binding = legacy_view
    registration = binding.source.parent.parent / 'mac-inputs'
    move = mac_input_view.atomic_files.rename_exclusive
    def interrupt(stage, path):
        if path == binding.destination:
            raise InterruptedError()
        move(stage, path)
    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view.atomic_files, 'rename_exclusive', interrupt)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare_links(root, work, [*entries, binding])
    published = work / 'inputs/global/objective.md'
    staged = next(path for path in registration.iterdir() if path.is_symlink()
                  and path.readlink() == binding.source)
    assert published.is_symlink() and not (registration / 'ready').exists()
    with pytest.raises(ValueError, match='Inactive'):
        mac_input_view.registered_sources(root, work)
    if damage:
        path = staged if damage == 'staged' else published
        path.rename(root / 'saved-link')
        path.symlink_to((root / 'saved-link').readlink())
        with pytest.raises(ValueError, match='link changed'):
            list(mac_input_view._frozen_indexes(root, work, prefix, public, None))
        assert published.is_symlink() and staged.is_symlink()
        assert not (registration / 'retiring').exists()
        return
    sync = mac_input_view.fsync_directory
    def interrupt_retirement(directory):
        if directory == published.parent:
            raise InterruptedError()
        sync(directory)
    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view, 'fsync_directory', interrupt_retirement)
        with pytest.raises(InterruptedError):
            list(mac_input_view._frozen_indexes(root, work, prefix, public, None))
    assert (registration / 'retiring').exists() and not (registration / 'ready').exists()
    with pytest.raises(ValueError, match='Inactive'):
        mac_input_view.registered_sources(root, work)
    detached, = mac_input_view._frozen_indexes(root, work, prefix, public, None)
    assert not registration.exists() and not published.is_symlink()
    assert binding.source.samefile(public / binding.source.name)
    mac_input_view.prepare_links(root, work, [*entries, detached])
    assert mac_input_view.registered_sources(root, work)[binding.destination] == detached.source
    assert not binding.destination.samefile(binding.source)


def test_links_keep_existing_files_and_reopen_without_duplicating_data(layout):
    root, work, entries = layout
    catalogue = entries[-2].source
    original = catalogue.stat()
    mac_input_view.prepare_links(*layout)
    assert all(e.destination.lstat().st_nlink == 1 for e in entries if e.destination.is_symlink())
    links = [entry.destination.lstat().st_ino for entry in entries]
    mac_input_view.prepare_links(root, work, reversed(entries))
    assert [entry.destination.lstat().st_ino for entry in entries] == links
    assert original.st_ino == catalogue.stat().st_ino and not catalogue.is_symlink()
    assert (work / 'inputs/parents/004/artifacts').is_dir()
    assert all(e.destination.samefile(e.source) for e in entries)
    assert (work / 'inputs/history/nodes/parent/002/index.json').is_file()
    assert not (work / 'inputs/history/nodes/branch/006').exists()


def test_interrupted_publication_reuses_first_link(layout, monkeypatch):
    import os
    move = mac_input_view.atomic_files.rename_exclusive
    seen = []
    def interrupt(stage, path):
        if path.is_relative_to(layout[1]):
            if seen:
                raise InterruptedError()
            seen.append(path)
        move(stage, path)
    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view.atomic_files, 'rename_exclusive', interrupt)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare_links(*layout)
    first = seen[0].lstat()
    mac_input_view.prepare_links(*layout)
    assert os.path.samestat(first, seen[0].lstat())


@pytest.mark.parametrize('damage', ['link', 'directory', 'file', 'missing', 'unregistered', 'foreign'])
def test_links_fail_closed_on_drift(layout, damage):
    root, work, entries = layout
    entry = entries[-1]
    if damage == 'foreign':
        entry.destination.symlink_to(entry.source)
    else:
        mac_input_view.prepare_links(*layout)
    if damage in {'link', 'missing'}:
        entry.destination.unlink()
        if damage == 'link':
            entry.destination.symlink_to(entry.source)
    elif damage == 'directory':
        parent = entry.destination.parent
        parent.rename(root / 'old')
        parent.mkdir()
    elif damage == 'file':
        entry.source.rename(root / 'old')
        write(entry.source, dict(ok=True))
    elif damage == 'unregistered':
        (work / 'inputs/secret').symlink_to(root)
    with pytest.raises((OSError, ValueError, UnsupportedExecution)):
        mac_input_view.prepare_links(*layout)
    if damage == 'missing':
        assert not entry.destination.is_symlink()


@pytest.mark.parametrize('paths', [('a','a/b'), ('A/x','a/y'), ('é','e\u0301'), ('../escape','a')])
def test_invalid_layout_has_no_workspace_effects(layout, paths):
    root, work, entries = layout
    before = set(work.rglob('*'))
    with pytest.raises(ValueError):
        mac_input_view.prepare_links(root, work, [
            views.InputBinding(work / 'inputs' / name, entries[-1].source, 'material') for name in paths])
    assert set(work.rglob('*')) == before


def test_retirement_preserves_originals_and_accepts_new_export_generation(layout):
    root, work, entries = layout
    export = root / 'code-export'
    export.mkdir()
    code = views.InputBinding(work/'inputs/code', export, 'code')
    bindings = (*entries, code)
    mac_input_view.prepare_links(root, work, bindings)
    mac_input_view.retire(root, work)
    assert all(row.source.exists() for row in bindings)
    assert not any(row.destination.is_symlink() for row in bindings)
    assert (work/'inputs/parents/004/artifacts').is_dir()
    export.rename(root/'retired-code')
    export.mkdir()
    mac_input_view.prepare_links(root, work, bindings)
    assert code.destination.samefile(export)


def test_retirement_does_not_remove_replaced_link(layout):
    root, work, entries = layout
    mac_input_view.prepare_links(*layout)
    path = entries[-1].destination
    path.unlink()
    path.symlink_to(entries[-1].source)
    with pytest.raises(ValueError, match='link changed'):
        mac_input_view.retire(root, work)
    assert all(row.destination.exists() for row in entries)


def test_retirement_resumes_after_interruption(layout, monkeypatch):
    root, work, entries = layout
    mac_input_view.prepare_links(*layout)
    sync = mac_input_view.fsync_directory
    def interrupt(path):
        if path.is_relative_to(work):
            raise InterruptedError()
        sync(path)
    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view, 'fsync_directory', interrupt)
        with pytest.raises(InterruptedError):
            mac_input_view.retire(root, work)
    mac_input_view.prepare_links(*layout)
    assert all(row.destination.samefile(row.source) for row in entries)


def test_registered_link_cannot_have_another_name(layout):
    import os
    root, work, entries = layout
    mac_input_view.prepare_links(*layout)
    path = entries[-1].destination
    os.link(path, root / 'alias', follow_symlinks=False)
    with pytest.raises(ValueError, match='link changed'):
        mac_input_view.prepare_links(*layout)
    with pytest.raises(ValueError, match='link changed'):
        mac_input_view.retire(root, work)
    assert path.is_symlink()


@pytest.mark.parametrize('readonly', ['protected', 'live_readonly'])
def test_write_inventory_counts_only_distinct_writable_names(tmp_path, readonly):
    work = tmp_path / 'work'
    nested = work / 'nested'
    nested.mkdir(parents=True)
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    control = work / 'control'
    control.mkdir()
    plan = access_plan.AccessPlan(inputs=(), history=None, write_slots=(work, nested, artifacts),
                                  protected=(control,) if readonly == 'protected' else (),
                                  live_readonly=(control,) if readonly == 'live_readonly' else ())
    original = tmp_path / 'original'
    original.touch()
    (control / 'read-only').hardlink_to(original)
    first = nested / 'draft'
    first.touch()
    (artifacts / 'second').hardlink_to(first)
    mac_input_view._check_writes(plan, None)
    # Visiting nested twice must not stand in for the third, protected name.
    alias = control / 'alias'
    alias.hardlink_to(first)
    with pytest.raises(UnsupportedExecution, match='hard link'):
        mac_input_view._check_writes(plan, None)
    alias.rename(tmp_path / 'external')
    with pytest.raises(UnsupportedExecution, match='hard link'):
        mac_input_view._check_writes(plan, None)


def test_project_slots_cannot_alias_other_draft_paths(layout):
    _, work, _ = layout
    name = work / 'inputs/project/src'
    entry = views.InputBinding(name, work / 'project/src', 'project_slot')
    assert mac_input_view._layout(work, [entry])[1] == {name: work / 'project/src'}
    for path in ('project/other', 'work/project-scratch', 'artifacts/project/other'):
        with pytest.raises(ValueError, match='relative directory'):
            mac_input_view._layout(work, [views.InputBinding(name, work / path, 'project_slot')])


def test_frozen_project_resolves_code_inside_run_and_keeps_visible_data_alias(tmp_path, monkeypatch):
    from scidiscovery.research_loop import mac_project, project_layout

    base, export, run = tmp_path / 'base', tmp_path / 'export', tmp_path / 'run'
    project = dict(base_root=str(base), editable=['pkg/src'], scratch=['build'], outputs=['out'])
    monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
    (base / 'pkg/src').mkdir(parents=True)
    (base / 'pkg/src/main.py').write_bytes(b'physical base')
    (base / 'config').write_text('config')
    (base / 'alias').symlink_to('config')
    entry = export / 'pkg/src/main.py'
    entry.parent.mkdir(parents=True)
    entry.write_bytes(b'accepted code')
    entry.chmod(0o555)
    targets = mac_project.experiment(project, run, export, tmp_path / 'output', tmp_path / 'tmp', None)
    script = run / 'pkg/src/main.py'
    assert script.resolve(strict=True) == script
    assert script.read_bytes() == b'accepted code' and script.stat().st_mode & 0o777 == 0o555
    assert not script.samefile(entry) and entry.parent not in targets
    assert (script.resolve().parents[2] / 'alias').samefile(base / 'config')
    assert (run / 'build').samefile(tmp_path / 'tmp/build')
    assert (run / 'out').samefile(tmp_path / 'output/project/out')


def test_frozen_project_cannot_merge_export_directories(tmp_path, monkeypatch):
    from scidiscovery.research_loop import mac_project, project_layout
    base, export = tmp_path / 'base', tmp_path / 'export'
    base.mkdir()
    source = export / 'src/Lib/a.py'
    source.parent.mkdir(parents=True)
    source.touch()
    project = dict(base_root=str(base), editable=['src'], scratch=[], outputs=[])
    monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
    # Simulate a case-sensitive source even on a case-insensitive host.
    monkeypatch.setattr(views._Inventory, 'walk', lambda self, root: [(source, None), (root/'lib/b.py', None)])
    with pytest.raises(UnsupportedExecution, match='Ambiguous frozen'):
        mac_project.experiment(project, tmp_path/'run', export, None, None, None)


@pytest.mark.parametrize('target', ['.git', 'pkg/.GiT/config', 'src', 'src/private', 'out', '..', '.'])
def test_project_link_never_grants_hidden_backing_or_ancestors(tmp_path, monkeypatch, target):
    from scidiscovery.research_loop import mac_project, project_layout

    base = tmp_path / 'base'
    for path in (base / '.git', base / 'pkg/.GiT', base / 'src/private', base / 'out', tmp_path / 'code/src'):
        path.mkdir(parents=True)
    (base / 'pkg/.GiT/config').touch()
    (base / 'alias').symlink_to(target)
    project = dict(base_root=str(base), editable=['src'], scratch=[], outputs=['out', 'pkg/out'])
    monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
    with pytest.raises(UnsupportedExecution, match='Project link'):
        list(mac_project.bindings(project, tmp_path / 'view', code=tmp_path / 'code',
                                  scratch=None, artifacts=tmp_path / 'artifacts', context=None))


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin project alias')
def test_bridge_project_entry_requires_live_registered_editable_slot(layout, monkeypatch):
    from scidiscovery.research_loop import experiment_client, experiments, worker_execution_bridge as bridge
    root, work, entries = layout
    slot = work / 'inputs/project/pkg/src'
    draft = work / 'project/pkg/src'
    draft.mkdir(parents=True)
    entry = draft / 'run.py'
    entry.write_text('print(1)')
    project = dict(base_root=str(root.parent / 'base'), editable=['pkg/src'], scratch=[], outputs=[],
                   base_identity=dict(object_format='sha1', commit='a' * 40))
    facts = experiment_client.client_bindings_from_facts(root, work, dict(project=project, direct_materials=[]),
        material_paths={}, material_sources={})
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda config: facts)
    config = dict(scope=dict(role='W'))
    mac_input_view.prepare_links(root, work, (*entries, views.InputBinding(slot, draft, 'project_slot')))
    args = ['run', '--script', 'inputs/project/pkg/src/run.py']
    assert bridge._arguments(args, work, config) == ['run', '--script', str(entry)]
    assert bridge._arguments(['compile', '--implementation=' + args[2]], work, config) == [
        'compile', '--implementation=' + str(entry)]
    (draft / 'alias.py').symlink_to(entry)
    for path in (slot / 'alias.py', slot / '../src/run.py', work / 'inputs/project/other/run.py'):
        with pytest.raises((experiments.CallerError, experiments.IntegrityError)):
            bridge._arguments(['run', '--payload', str(path)], work, config)
    with pytest.raises((experiments.CallerError, experiments.IntegrityError)):
        bridge._arguments(args, work, dict(scope=dict(role='A')))
    slot.unlink()
    slot.symlink_to(draft)
    with pytest.raises(experiments.IntegrityError):
        bridge._arguments(args, work, config)
