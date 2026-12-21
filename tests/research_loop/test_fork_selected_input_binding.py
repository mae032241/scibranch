"""Exact inherited generated inputs retain their declared physical originals."""
import sys

import pytest

from execution_fixtures import execution_registry
from accepted_task_fixtures import retain_accepted_task
from test_history_handoff import scene

from scidiscovery.research_loop import contracts as c, experiments, fork_sources, originals


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin wake owner selection')
def test_inherited_wake_uses_frozen_source_without_a_local_job(scene, tmp_path):
    root = tmp_path / 'producer'
    identity = dict(goal_id='wake-producer', settings_ref=dict(path=str(root / 'settings.json')))
    controls = retain_accepted_task(root, scene / originals.FORK_DIRECTORY, identity,
        dict(step=3, role='W', history={}))
    path = 'project/nodes/003/work/execution-results/call/outputs/answer'
    actual = root / path
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b'42')
    closure = fork_sources._Closure()
    closure.science_ref(originals.NodeSource(identity, 3, str(root), root), experiments.proof(actual))
    c.write(scene / originals.MANIFEST, dict(version=2, kind='scientific_fork',
        entries=[*controls, *closure.entries.values()], origins=closure.origins,
        prefix_entries=[dict(step=3, origin_identity=identity)]))
    assert originals.resolve_root_ref(scene, dict(path=path, size_bytes=2)) == actual
    with pytest.raises(ValueError, match='frozen binding'):
        originals.resolve_root_ref(scene, dict(path=path, size_bytes=3))
    other = scene / path.replace('/003/', '/other/')
    other.parent.mkdir(parents=True)
    other.write_bytes(b'ordinary')
    assert originals.resolve_root_ref(scene, dict(path=str(other))) == other


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author input registration')
def test_nested_author_recovery_checks_ancestor_material_and_private_omission(tmp_path, monkeypatch):
    from scidiscovery.research_loop import access_plan, execution_authority, fork_runtime, mac_input_view
    from scidiscovery.research_loop import shared_input_views as views

    root = tmp_path / 'child'
    work = c.workspace(root, 3)
    work.mkdir(parents=True)
    producer = tmp_path / 'producer'
    parent = tmp_path / 'parent'
    identity = dict(goal_id='producer', settings_ref=dict(path=str(producer / 'settings.json')))
    selected = dict(goal_id='parent', settings_ref=dict(path=str(parent / 'settings.json')))
    closure = fork_sources._Closure()
    owner = originals.NodeSource(identity, 1, str(producer), producer)
    rows = []
    for name in ('answer', 'originals/private'):
        source = producer / 'host-history' / name
        c.write(source, dict(name=name))
        row = dict(path='inputs/recovered/001/call/' + name, source=str(source),
                   size_bytes=source.stat().st_size)
        rows.append(row)
        closure.science_ref(owner, row)
    # The first object also has a declared control role, so this fork
    # transported it. The omitted one is still a direct scientific locator.
    closure.add(owner, 'host-history/answer')
    entry = closure.entry(identity, 'host-history/answer')
    retained = root / originals.FORK_DIRECTORY / entry['storage_path']
    retained.parent.mkdir(parents=True)
    retained.write_bytes((producer / entry['path']).read_bytes())
    entry['content_sha256'] = originals._content_digest(retained)
    closure.origins['parent'] = dict(identity=selected, original_root=str(parent))
    c.write(root / originals.MANIFEST, dict(version=2, kind='scientific_fork',
        entries=list(closure.entries.values()), origins=closure.origins))
    job = dict(step=3, role='W', history=dict(prefix={}, execution_recovery_materials=rows),
               direct_refs=[], direct_materials=[])
    source = originals.for_origin(root, selected, step=3)
    facts = views.load_source_facts(root, job, work)
    assert facts['material_paths'][rows[0]['path']] == retained
    display = root / 'author/science-task.json'
    c.write(display, {})
    mac_input_view.prepare_links(root, work, [
        views.InputBinding(work / access_plan.AUTHOR_TASK, display, 'author'),
        views.InputBinding(work / rows[0]['path'], retained, 'author')])
    authority = execution_authority.job_facts(root, job, base={}, policy={}, sources={})
    monkeypatch.setattr(fork_runtime, '_load_selected_base_facts',
        lambda *args, **kwargs: (dict(job), dict(sources={}, authority=authority)))

    def validate():
        fork_runtime._load_selected_job_facts(root, work, job, base={}, policy={}, head={},
            selected=dict(source=source, job=job))

    validate()
    assert not (work / rows[1]['path']).exists()
    (producer / 'host-history/originals/private').unlink()
    with pytest.raises(FileNotFoundError):
        validate()


@pytest.fixture
def selected_page(tmp_path):
    """A copied task control and one real generated page; no execution grant."""
    root = tmp_path / 'producer'
    path = 'project/nodes/003/inputs/history/index.json'
    actual = root / path
    c.write(actual, dict(nodes=[], limitation='No scientific conclusion is asserted.'))
    material = dict(path='inputs/history/index.json', source=str(actual),
        size_bytes=actual.stat().st_size)
    job = dict(step=3, role='W', history=dict(inputs=[material]))
    identity = dict(goal_id='selected-page-fixture', settings_ref=dict(path=str(root / 'settings.json')))
    store = tmp_path / 'child' / originals.FORK_DIRECTORY

    def entry(relative, visibility):
        row = dict(origin_identity=identity, path=relative,
            size_bytes=(root / relative).stat().st_size, mode=0o400,
            storage_path=f'inherited/{originals.identity_key(identity)}/{relative}',
            visibility=visibility)
        if originals.requires_host_proof_digest(row):
            row['content_sha256'] = originals._content_digest(root / relative)
        return row

    controls = retain_accepted_task(root, store, identity, job)

    def source(visibility='scientific_input'):
        entries = [*controls, *([entry(path, visibility)] if visibility is not None else [])]
        snapshot = originals._snapshot(dict(entries=entries, origins={originals.identity_key(identity):
            dict(identity=identity, original_root=str(root))}))
        return originals._snapshot_source(store, snapshot, identity, 3)

    return root, path, actual, material, source


@pytest.mark.parametrize('visibility', ['scientific_input', 'historical_science'])
def test_inherited_self_source_uses_exact_selected_original(selected_page, visibility):
    root, path, actual, material, source = selected_page
    owner = source(visibility)
    proof = dict(experiments.proof(actual), path=path)
    (root / 'jobs/003.json').unlink()
    assert originals.resolve_ref(owner, proof) == actual
    assert originals.source_job(owner)['history']['inputs'] == [material]
    entry = owner._index[(originals.identity_key(owner.origin_identity), path)][0]
    assert not (owner.storage_root / entry['storage_path']).exists()


@pytest.mark.parametrize('visibility', [None, 'host_proof', 'effect_only', 'private_snapshot'])
def test_self_source_requires_exact_scientific_membership(selected_page, visibility):
    root, path, _, _, source = selected_page
    with pytest.raises(ValueError, match='Selected scientific input original is unavailable'):
        originals._logical_input(root, path, source=source(visibility))


def test_missing_inherited_self_source_does_not_reconstruct_or_copy(selected_page):
    _, path, actual, _, source = selected_page
    owner = source()
    actual.unlink()
    with pytest.raises(FileNotFoundError):
        originals.resolve_ref(owner, dict(path=path))
    assert not actual.exists()


def test_inherited_self_source_retains_saved_original_identity(selected_page):
    _, path, actual, _, source = selected_page
    owner = source()
    proof = dict(experiments.proof(actual), path=path)
    replacement = actual.with_name('replacement.json')
    replacement.write_bytes(actual.read_bytes())
    replacement.replace(actual)
    with pytest.raises(ValueError, match='identity changed'):
        originals.resolve_ref(owner, proof)


@pytest.mark.parametrize('changed', ['entry', 'reference'])
def test_inherited_self_source_retains_exact_size_checks(selected_page, changed):
    _, path, actual, _, source = selected_page
    owner = source()
    ref = dict(path=path, size_bytes=actual.stat().st_size)
    if changed == 'entry':
        owner._index[(originals.identity_key(owner.origin_identity), path)][0]['size_bytes'] += 1
        ref.pop('size_bytes')
        message = 'Original size changed'
    else:
        ref['size_bytes'] += 1
        message = 'differs from its frozen binding'
    with pytest.raises(ValueError, match=message):
        originals.resolve_ref(owner, ref)


def test_missing_local_self_source_stays_unavailable(selected_page):
    root, path, actual, _, source = selected_page
    inherited = source()
    local = originals.NodeSource(inherited.origin_identity, 3, str(root), root)
    actual.unlink()
    with pytest.raises((FileNotFoundError, ValueError)):
        originals.resolve_ref(local, dict(path=path))


@pytest.fixture
def declared_reused_page(tmp_path):
    """A selected task declaration whose page source belongs to an earlier task."""
    root = tmp_path / 'producer'
    actual_path = 'project/nodes/002/inputs/history/nodes/001/0001.json'
    actual = root / actual_path
    c.write(actual, dict(text='Exact existing history page.'))
    row = dict(path='inputs/history/nodes/001/0001.json', source=str(actual),
        size_bytes=actual.stat().st_size)
    alias = 'project/nodes/003/' + row['path']
    identity = dict(goal_id='reused-page-producer', settings_ref=dict(path=str(root / 'settings.json')))
    selected = originals.NodeSource(identity, 3, str(root), root)
    c.write(root / 'jobs/003.json', dict(step=3, history=dict(inputs=[row])))
    return root, actual_path, actual, row, alias, selected


def test_selected_page_closure_keeps_alias_and_actual_source(declared_reused_page):
    root, actual_path, actual, row, alias, selected = declared_reused_page
    closure = fork_sources._Closure()
    closure.add(selected, alias, proof=row, visibility='scientific_input')
    closure.science_ref(selected, row)
    assert closure.entry(selected.origin_identity, alias)['visibility'] == 'scientific_input'
    assert closure.entry(selected.origin_identity, actual_path)['visibility'] == 'historical_science'
    assert closure.paths == {}  # Scientific locators do not schedule copies.
    assert not (root / alias).exists() and actual.is_file()


def bound_page_owner(tmp_path, declared, *, ambiguous=False):
    root, _, actual, row, _, parent = declared
    child = tmp_path / 'child'
    identity = dict(goal_id='reused-page-child', settings_ref=dict(path=str(child / 'settings.json')))
    owner = originals.NodeSource(identity, 3, str(child), child)
    origins = {originals.identity_key(parent.origin_identity):
        dict(identity=parent.origin_identity, original_root=str(root))}
    if ambiguous:
        other = dict(goal_id='overlapping-page-origin',
            settings_ref=dict(path=str(root / 'project/settings.json')))
        origins[originals.identity_key(other)] = dict(identity=other, original_root=str(root / 'project'))
    c.write(child / originals.MANIFEST, dict(version=2, kind='scientific_fork', entries=[], origins=origins))
    c.write(child / 'jobs/003.json', dict(step=3, history=dict(inputs=[row])))
    return owner, actual


def test_selected_page_closure_maps_bound_ancestor_origin(tmp_path, declared_reused_page):
    root, actual_path, _, row, alias, parent = declared_reused_page
    selected, _ = bound_page_owner(tmp_path, declared_reused_page)
    closure = fork_sources._Closure()
    closure.add(selected, alias, proof=row, visibility='scientific_input')
    closure.science_ref(selected, row)
    assert closure.entry(selected.origin_identity, alias)['visibility'] == 'scientific_input'
    assert closure.entry(parent.origin_identity, actual_path)['visibility'] == 'historical_science'
    assert closure.origins[originals.identity_key(parent.origin_identity)]['original_root'] == str(root)
    assert closure.paths == {}


def test_selected_page_closure_leaves_unbound_external_source_typed(tmp_path, declared_reused_page):
    _, actual_path, _, row, alias, parent = declared_reused_page
    child = tmp_path / 'unbound-child'
    child.mkdir()
    identity = dict(goal_id='unbound-page-child', settings_ref=dict(path=str(child / 'settings.json')))
    selected = originals.NodeSource(identity, 3, str(child), child)
    closure = fork_sources._Closure()
    closure.add(selected, alias, proof=row, visibility='scientific_input')
    closure.science_ref(selected, row)
    assert closure.entry(selected.origin_identity, alias)['visibility'] == 'scientific_input'
    assert closure.entry(parent.origin_identity, actual_path, required=False) is None


def test_selected_page_closure_rejects_ambiguous_ancestor_origin(tmp_path, declared_reused_page):
    _, _, _, row, _, _ = declared_reused_page
    selected, _ = bound_page_owner(tmp_path, declared_reused_page, ambiguous=True)
    with pytest.raises(ValueError, match='no unique exact original origin'):
        fork_sources._Closure().science_ref(selected, row)


def test_fork_repair_uses_bound_ancestor_objects_without_reopening_manifest(tmp_path, monkeypatch):
    from scidiscovery.research_loop import engineering

    producer, parent, child = (tmp_path / name for name in ('producer', 'parent', 'child'))
    data = dict(goal_id='producer', settings_ref=dict(path=str(producer / 'settings.json')))
    task = dict(goal_id='parent', settings_ref=dict(path=str(parent / 'settings.json')))
    closure = fork_sources._Closure()
    owner = originals.NodeSource(data, 1, str(producer), producer)
    producer.mkdir()
    work = c.workspace(child, 4)
    copies = work / 'inputs/repair'
    copies.mkdir(parents=True)
    objects = {}
    for name in ('source.py', 'artifact'):
        raw = producer / name
        raw.write_bytes(name.encode())
        (copies / name).write_bytes(raw.read_bytes())
        objects[name] = dict(path=str(raw), size_bytes=raw.stat().st_size)
        closure.science_ref(owner, objects[name])
    closure.origins[originals.identity_key(task)] = dict(identity=task, original_root=str(parent))
    snapshot = originals._snapshot(dict(entries=list(closure.entries.values()), origins=closure.origins))
    origin = originals.NodeSource(task, 4, str(parent), child / originals.FORK_DIRECTORY, snapshot=snapshot)
    repair = dict(objects=objects)
    job = dict(fork_source=dict(job={}), engineering_repair=repair)
    selected = dict(task_origin=origin, job=dict(engineering_repair=repair))
    monkeypatch.setattr(originals, '_manifest', lambda *_: pytest.fail('reopened accepted fork manifest'))

    assert engineering.verified_inputs(child, job, work, selected=selected) == {
        path.relative_to(work): path for path in (copies / 'source.py', copies / 'artifact')}
    (copies / 'artifact').write_bytes(b'changed!')
    with pytest.raises(ValueError, match='Repair input copy changed'):
        engineering.verified_inputs(child, job, work, selected=selected)
    (copies / 'artifact').write_bytes(b'artifact')
    objects['source.py']['origin_identity'] = task
    with pytest.raises(ValueError, match='declared original membership'):
        engineering.verified_inputs(child, job, work, selected=selected)
