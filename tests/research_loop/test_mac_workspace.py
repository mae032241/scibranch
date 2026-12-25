"""Real accepted jobs and public indexes, no model calls."""
import sys
from pathlib import Path

import pytest

from scidiscovery.research_loop import access_plan, accepted_prefix, contracts as c
from scidiscovery.research_loop import mac_input_view, shared_input_views as views
from test_history_handoff import finish, scene


@pytest.fixture
def worker(scene):
    return task_inputs(scene, 'W')


def task_inputs(scene, role):
    finish(scene, 1, 'H', [], action='wait')
    job = c.build_job(scene, 2, role, [1])
    work = c.workspace(scene, 2)
    facts = views.load_source_facts(scene, job, work)
    return facts, access_plan.preview(facts, workspace='workspace-write', code_mounts=[])


@pytest.mark.parametrize('role', ['H', 'A', 'E'])
def test_ordinary_role_workspace(scene, role, tmp_path, monkeypatch):
    from pathlib import Path
    from scidiscovery.research_loop import experiment_client, mac_codex, native_app_server
    from scidiscovery.research_loop.experiments import UnsupportedExecution

    prefix = tmp_path/'homebrew'
    (prefix/'bin').mkdir(parents=True)
    monkeypatch.setattr(experiment_client, 'HOMEBREW_PREFIX', prefix)
    facts, plan = task_inputs(scene, role)
    work = facts['work']
    options = dict(workspace='workspace-write', network=False, web='disabled')

    def prepare(inputs):
        return mac_codex.prepare(inputs, code_mounts=[], options=options, executable=Path(sys.executable).resolve())

    for change in (dict(formal_review={'selected': True}), dict(final_only=True), dict(purpose='closeout')):
        with pytest.raises(UnsupportedExecution):
            prepare(dict(facts, job=dict(facts['job'], **change)))
        assert not mac_input_view.registered(scene, work)
    config = native_app_server.tomllib.loads('\n'.join(prepare(facts)[1::2]))
    rules = config['permissions'][config['default_permissions']]['filesystem']
    assert rules[str(prefix/'bin')] == 'read'
    if sys.platform == 'darwin':
        assert rules[str(Path(sys.base_prefix).resolve())] == 'read'
        assert rules['/System/Library/Perl'] == 'read'
        if sys.prefix != sys.base_prefix:
            assert rules[str(Path(sys.prefix).resolve())] == 'read'
        assert str(Path(views.__file__).resolve().parents[2]) not in rules
    assert str(work/views.EXPERIMENT_BIN) not in rules
    assert {path for path, mode in rules.items() if mode == 'write'} == {
        str(work/name) for name in ('work', 'artifacts', 'experiments')}
    assert (work/'inputs/global/objective.md').is_file()
    assert (work/'inputs/parents/001/conclusion.json').is_file()
    assert len(mac_input_view.history_nodes(facts, plan)) == 1
    mac_input_view.retire(scene, work)


@pytest.mark.parametrize('layout', ['uv-alias', 'pinned', 'other-store', 'login-in-store', 'home-in-venv'])
def test_codex_venv_scopes_uv_links(worker, tmp_path, monkeypatch, layout):
    from scidiscovery.research_loop import experiment_client, mac_codex, native_app_server
    facts, _ = worker
    store = tmp_path / ('other' if layout == 'other-store' else 'python')
    venv, base = tmp_path/'framework/.venv', store/'cpython-3.12.16'
    alias = base.with_name('cpython-3.12')
    (base/'bin').mkdir(parents=True)
    (base/'bin/python3.12').touch()
    alias.symlink_to(base)
    (venv/'bin').mkdir(parents=True)
    selected = base if layout == 'pinned' else alias
    (venv/'bin/python').symlink_to(selected/'bin/python3.12')
    monkeypatch.setattr(sys, 'prefix', str(venv))
    monkeypatch.setattr(experiment_client, 'MAC_PYTHON', base)
    kwargs = dict(code_mounts=[], executable=Path(sys.executable).resolve(),
                  options=dict(workspace='workspace-write', network=False, web='disabled'))
    if layout in ('login-in-store', 'home-in-venv'):
        from scidiscovery.research_loop.experiments import UnsupportedExecution
        if layout == 'login-in-store':
            facts = dict(facts, policy=dict(codex_store=dict(login=str(store/'login'))))
        else:
            kwargs['home'] = venv/'research-home'
        with pytest.raises(UnsupportedExecution, match='private profile'):
            mac_codex.prepare(facts, **kwargs)
        return
    flags = mac_codex.prepare(facts, **kwargs)
    try:
        config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
        rules = config['permissions'][config['default_permissions']]['filesystem']
        assert rules[str(venv)] == rules[str(base)] == 'read'
        assert rules.get(str(store)) == ('read' if layout == 'uv-alias' else None)
        assert str(venv.parent) not in rules and str(store.parent) not in rules
    finally:
        mac_input_view.retire(facts['root'], facts['work'])


@pytest.mark.parametrize('layout', ['installed', 'redirected', 'outside-sdk', 'missing'])
def test_codex_developer_tools_are_bounded(worker, tmp_path, monkeypatch, layout):
    from scidiscovery.research_loop import experiment_client, mac_codex, native_app_server
    facts, _ = worker
    clt = tmp_path/'CommandLineTools-🧪'
    monkeypatch.setattr(experiment_client, 'COMMAND_LINE_TOOLS', clt)
    monkeypatch.setattr(experiment_client, 'MAC_PYTHON', Path('/usr/local'))
    if layout == 'redirected':
        clt.symlink_to(facts['root'], target_is_directory=True)
    elif layout != 'missing':
        (clt/'SDKs/MacOSX27.sdk').mkdir(parents=True)
        (clt/'SDKs/MacOSX.sdk').symlink_to('MacOSX27.sdk' if layout == 'installed' else facts['root'])
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(sys.executable).resolve(),
                              options=dict(workspace='workspace-write', network=False, web='disabled'))
    try:
        config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
        rules = config['permissions'][config['default_permissions']]['filesystem']
        assert rules.get(str(clt)) == ('read' if layout in ('installed', 'outside-sdk') else None)
        assert str(facts['root']) not in rules
        assert not {'/', '/Library', '/Library/Developer', '/usr', '/usr/local', '/System', str(Path.home())} & rules.keys()
        shell = config['shell_environment_policy']['set']
        assert shell['TMPDIR'] == str(facts['work']/'work')
        assert shell.get('DEVELOPER_DIR') == (str(clt) if layout in ('installed', 'outside-sdk') else None)
        sdk = shell.get('SDKROOT')
        assert sdk == (str(clt/'SDKs/MacOSX.sdk') if layout == 'installed' else None)
    finally:
        mac_input_view.retire(facts['root'], facts['work'])


def test_initial_hypothesis_has_no_experiment_client(scene):
    from scidiscovery.research_loop.experiments import UnsupportedExecution

    job = c.build_job(scene, 1, 'H', [])
    work = c.workspace(scene, 1)
    facts = views.load_source_facts(scene, job, work)
    options = dict(workspace='workspace-write', web='disabled')
    facts['job'] = dict(job, experiment_mode='local')
    facts['policy'] = dict(experiment_mode='local', execution_config=dict(executor='docker_execution:experiment'))
    unexpected = dict(facts, native=dict(facts['native'], experiment_launcher=work/views.EXPERIMENT_BIN/'exp'))
    with pytest.raises(UnsupportedExecution):
        with mac_input_view.task_view(unexpected, code_mounts=[], options=options):
            pytest.fail('Unexpected experiment client')
    assert not mac_input_view.registered(scene, work)
    with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
        assert plan.history.count == 0
        assert work/'code' not in plan.write_slots
        assert (work/'inputs/global/objective.md').is_file()
    mac_input_view.retire(scene, work)


def test_real_worker_reopens_its_own_indexes(worker):
    facts, plan = worker
    public = plan.history.root
    entity = public / 'entities/work/key-test/value.json'
    c.write(entity, {'generation': 1})
    entries = mac_input_view.prepare(facts, plan)
    base = facts['work'] / 'inputs'
    table = base / 'history/breadth-table.json'
    initial = table.read_bytes()
    frozen_entity = base / 'history/entities/work/key-test/value.json'
    for frozen, original in ((table, public / table.name), (frozen_entity, entity)):
        assert frozen.read_bytes() == original.read_bytes() and not frozen.samefile(original)
        assert frozen.stat().st_mode & 0o777 == 0o400
    assert (base / 'global/objective.md').read_text().startswith('Test a revised')
    parent = base / 'parents/001/conclusion.json'
    assert parent.samefile(facts['root'] / 'native-evidence/001/science-output.json')
    assert parent.resolve().is_relative_to(public)
    assert all(entry.source != public for entry in entries)
    c.write(public / table.name, {'generation': 2})
    c.write(entity, {'generation': 2})
    assert mac_input_view.prepare(facts, plan) == entries
    mac_input_view.retire(facts['root'], facts['work'])
    c.write(facts['root'] / accepted_prefix.PENDING, {})
    assert mac_input_view.prepare(facts, plan) == entries
    assert c.read(frozen_entity) == {'generation': 1}
    assert table.read_bytes() == initial and not table.samefile(public / table.name)


@pytest.mark.parametrize('name', ['breadth-table.json', 'entities/work/key-test/value.json'])
def test_history_index_mutation_cannot_change_public_bytes(worker, name):
    facts, plan = worker
    original = plan.history.root / name
    c.write(original, {'generation': 1})
    mac_input_view.prepare(facts, plan)
    frozen = facts['work'] / 'inputs/history' / name
    frozen.chmod(0o600)
    frozen.write_bytes(b'changed')
    assert c.read(original) == {'generation': 1}
    with pytest.raises(ValueError, match='Frozen history indexes changed'):
        mac_input_view.prepare(facts, plan)


def test_unfinished_publication_cannot_supply_a_new_snapshot(worker):
    facts, plan = worker
    c.write(facts['root'] / accepted_prefix.PENDING, {})
    with pytest.raises(ValueError, match='different history prefix'):
        mac_input_view.prepare(facts, plan)


@pytest.mark.parametrize('damage', [None, 'snapshot', 'event', 'later'])
def test_cold_history_uses_exact_task_cut_after_publication(worker, damage):
    facts, plan = worker
    root, work = facts['root'], facts['work']
    public = plan.history.root
    table = public / 'breadth-table.json'
    original = table.read_bytes()
    history = facts['job']['history']
    tip = history['prefix']['tip']
    finish(root, 2, 'W', [1])
    c.write(table, dict(later=True))
    c.write(public / 'entities/work/key-later/value.json', dict(later=True))
    if damage:
        if damage == 'snapshot':
            (root / history['breadth_snapshot']['path']).unlink()
        elif damage == 'event':
            member = accepted_prefix._member_path(root, history['prefix'], tip['origin_identity'], tip['step'])
            Path(c.read(member)['scientific_event']['path']).unlink()
        else:
            history['breadth_snapshot'] = c.read(root / 'native-evidence/002/result-identity.json')['breadth_snapshot']
        with pytest.raises((FileNotFoundError, ValueError)):
            mac_input_view.prepare(facts, plan)
        assert not mac_input_view.registered(root, work)
        assert not (views._binding(root, work).parent / 'mac-history-v2').exists()
        return
    mac_input_view.prepare(facts, plan)
    restored = work / 'inputs/history'
    assert (restored / table.name).read_bytes() == original
    assert not (restored / 'entities/work/key-later').exists()
    assert not (restored / Path(tip['navigation']['path']).parent.parent / '002').exists()
    assert c.read(table) == dict(later=True)


def test_cold_history_recovery_preserves_published_entity_pages(scene, monkeypatch):
    from scidiscovery.research_loop import accepted_budget, accepted_search, controller, execution_recovery
    from test_publication_read_ownership import _publication, _prepare, _commit

    first = _publication(scene, monkeypatch, role='W')
    pending = _prepare(scene, first)
    rows = pending['search_delta']['rows']
    rows[accepted_search.key('work', 'fixture')] = dict(work_ref='fixture', status='deferred')
    rows[accepted_search.key('candidate', 'internal')] = dict(first_step=1, public_reference='published',
                                                              observation=dict(id='internal'))
    prefix = _commit(scene, pending, first['inventory'], first['seal'])
    public = accepted_prefix.visibility(scene, prefix)
    names = ['breadth-table.json', 'entities/work/key-fixture/value.json',
             'entities/candidate/key-published/value.json']
    expected = {name: (public / name).read_bytes() for name in names}
    with controller._writer(scene):
        ref = dict(path=f'{execution_recovery.DIRECTORY}/001/fixture-original/000001.json')
        execution_recovery._publish_fact(scene, accepted_budget.read(scene), 1, 'fixture-original', ref, dict(row=None))
    snapshot = accepted_budget.read(scene)['search_ref']
    assert snapshot['path'].startswith(execution_recovery.DIRECTORY)
    member = accepted_prefix.member(scene, prefix, 1)
    for name in names:
        c.write(public / name, dict(later=True))
    store = scene / 'restored'
    mac_input_view._restore_indexes(scene, store, prefix, [member], snapshot, None)
    assert {name: (store / name).read_bytes() for name in names} == expected
    assert not (store / 'entities/candidate/key-internal').exists()


def test_cold_fork_recovery_uses_child_seed_for_inherited_tip(worker, tmp_path):
    from scidiscovery.research_loop import accepted_budget, controller, execution_recovery, fork_service
    facts, _ = worker
    parent = facts['root']
    with controller._writer(parent):
        pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=60, max_steps=4)
    preview = fork_service.preview(parent, 2, child, budget=limits)
    fork_service.create(parent, 2, child, budget=limits, expected_preview_id=preview['preview_id'],
                        operation_id='mac-fork-recovery')
    state = accepted_budget.read(child)
    prefix = state['prefix']
    assert prefix['tip']['origin_identity'] != prefix['branch']
    member = accepted_prefix.member(child, prefix, 1)
    expected = (accepted_prefix.visibility(child, prefix) / 'breadth-table.json').read_bytes()
    with controller._writer(child):
        ref = dict(path=f'{execution_recovery.DIRECTORY}/001/fixture-original/000001.json')
        execution_recovery._publish_fact(child, state, 1, 'fixture-original', ref, dict(row=None))
    snapshot = accepted_budget.read(child)['search_ref']
    assert snapshot['path'].startswith(execution_recovery.DIRECTORY)
    store = child / 'restored'
    mac_input_view._restore_indexes(child, store, prefix, [member], snapshot, None)
    assert (store / 'breadth-table.json').read_bytes() == expected
    (child / snapshot['path']).unlink()
    with pytest.raises((FileNotFoundError, ValueError)):
        mac_input_view._restore_indexes(child, child / 'missing', prefix, [member], snapshot, None)


def test_history_indexes_accept_cross_volume_originals(worker, monkeypatch):
    import errno
    import os

    facts, plan = worker
    public = plan.history.root
    link = os.link

    def separate_volumes(source, target, **kwargs):
        if Path(source).is_relative_to(public) != Path(target).is_relative_to(public):
            raise OSError(errno.EXDEV, 'different volumes')
        return link(source, target, **kwargs)

    monkeypatch.setattr(os, 'link', separate_volumes)
    mac_input_view.prepare(facts, plan)
    table = facts['work'] / 'inputs/history/breadth-table.json'
    assert table.read_bytes() == (public / table.name).read_bytes()
    assert not table.samefile(public / table.name)


def test_long_author_parent_keeps_the_previous_public_display(tmp_path):
    from scidiscovery.research_loop import author_closeout, candidate_refs
    name = 'inputs/parents/001/conclusion.json'
    original = dict(scientific_result='x' * (2 * c.MAX_RESULT_BYTES), candidate_recommendation='internal')
    refs = {'internal': 'public'}
    previous = candidate_refs.public_science_fields(original, refs)
    directory = tmp_path / 'author-science-context'
    row = dict(item=dict(kind='framework'), source=tmp_path / 'raw', display=directory / name,
               name=name, source_value=original, display_value=previous)
    facts = dict(root=tmp_path, job=dict(step=2), manifest_path=tmp_path / 'author-science-context.json',
                 manifest=dict(version=1, step=2, candidate_references=refs), references=refs,
                 directory=directory, entries=[row], texts={})
    assert author_closeout.validate_science_context_from_facts(facts) == directory
    row['display_value'] = original
    with pytest.raises(ValueError, match='differs from its exact original'):
        author_closeout.validate_science_context_from_facts(facts)
    with pytest.raises(ValueError):
        c.json_bytes(candidate_refs.public_science_fields(dict(original, value=float('inf')), refs))


@pytest.mark.parametrize('fork,projected', [(False, False), (False, True), (True, False), (True, True)])
def test_parent_conclusion_keeps_selected_projection_and_owner(scene, tmp_path, monkeypatch, fork, projected):
    import json
    import os
    from scidiscovery.research_loop import accepted_budget, author_closeout, controller, fork_runtime, fork_service, native, originals
    from test_candidate_response_contract import response
    from test_history_handoff import source
    from test_mount_fact_consumers import _reads
    from test_portfolio_contract import raw_author

    source(scene)
    _, _, record = raw_author(scene, parents=(2,))
    payload = response()
    if projected:
        payload['extra_science'] = ['overflow-sentinel']
    raw = record / 'science-output.json'
    raw.write_bytes(json.dumps(payload).replace('"overflow-sentinel"', '1e999').encode())
    outcome = record / 'native-outcome.json'
    c.write(outcome, dict(c.read(outcome), raw_ref=c.file_ref(raw)))
    c.seal_result(scene, 3)
    job = c.build_job(scene, 4, 'H', [3])
    root = scene
    name = 'inputs/parents/003/conclusion.json'
    expected = c.workspace(scene, 4) / name if projected else raw
    before = expected.read_bytes()
    if fork:
        with controller._writer(scene):
            pass
        root = tmp_path / 'child'
        limits = dict(max_tokens=1000, max_seconds=60, max_steps=4)
        preview = fork_service.preview(scene, 4, root, budget=limits)
        fork_service.create(scene, 4, root, budget=limits, expected_preview_id=preview['preview_id'],
                            operation_id='mac-parent-view')
        job = fork_runtime.build_selected_job(root, 4)
    work = c.workspace(root, 4)
    path = work / name
    producers = {}
    job, policy, _, inputs = native._load_published_native_task(root, 4, material_sources=producers)
    with monkeypatch.context() as patch:
        counts = _reads(patch, {root / 'jobs/004.json', root / accepted_budget.HEAD, raw})
        material_path = originals.material_path

        def resolve_once(root, row):
            assert row['path'] != 'inputs/parents/003/scientific-original.json'
            return material_path(root, row)

        patch.setattr(originals, 'material_path', resolve_once)
        facts = views.load_source_facts(root, job, work, policy=policy, input_policy=inputs, material_sources=producers)
    assert counts == {raw: 1}
    assert facts['material_paths'][name].read_bytes() == before
    assert raw in facts['parent_original_paths']
    alias = path.with_name('scientific-original.json')
    if sys.platform != 'darwin':
        assert originals.resolve_root_ref(root, dict(path=str(path))) == expected
        if projected:
            altered = before.replace(b'Bounded comparison', b'Changed comparison')
            assert altered != before and len(altered) == len(before)
            expected.chmod(0o600)
            expected.write_bytes(altered)
            with pytest.raises(ValueError, match='projection changed'):
                views.load_source_facts(root, job, work)
            expected.write_bytes(before)
        info = raw.stat()
        raw.chmod(0o600)
        changed = raw.read_bytes().replace(b'Bounded comparison', b'Changed comparison')
        assert changed != raw.read_bytes()
        raw.write_bytes(changed)
        os.utime(raw, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(ValueError, match='digest changed'):
            views.load_source_facts(root, job, work)
        return
    if projected:
        logical = alias.relative_to(work).as_posix()
        assert facts['material_paths'][logical] == raw
        original = next(row for row in job['history']['inputs'] if row['path'] == logical)
        for key, changed in [('source', str(tmp_path / 'other')), ('size_bytes', original['size_bytes'] + 1)]:
            with monkeypatch.context() as patch:
                patch.setitem(original, key, changed)
                with pytest.raises(ValueError, match='Parent original differs'):
                    views.load_source_facts(root, job, work, policy=policy, input_policy=inputs, material_sources=producers)
    public = accepted_prefix.visibility(root, job['history']['prefix'])
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')):
        assert path.read_bytes() == before
        if projected:
            assert alias.samefile(raw) and alias.resolve().is_relative_to(public)
        assert originals.resolve_root_ref(root, dict(path=str(path))).read_bytes() == before
        assert views.load_source_facts(root, job, work)['material_paths'][name].read_bytes() == before
        c._validate_inputs(root, work, job)
        if fork:
            saved = work / 'saved-input'
            path.rename(saved)
            try:
                with pytest.raises((ValueError, OSError)):
                    c._validate_inputs(root, work, job)
            finally:
                saved.rename(path)
    mac_input_view.retire(root, work)
    assert expected.read_bytes() == before and not path.is_symlink()
    if fork and projected:
        plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
        saved = raw.with_suffix('.saved')
        raw.rename(saved)
        try:
            with pytest.raises(FileNotFoundError):
                mac_input_view.prepare(facts, plan)
            raw.write_bytes(saved.read_bytes())
            with pytest.raises(ValueError, match='differs from its accepted original'):
                mac_input_view.prepare(facts, plan)
        finally:
            saved.replace(raw)
    if projected:
        proof = author_closeout.science_context(root, job, c.host_record(work))
        facts['author'] = author_closeout.load_science_context_facts(root, job, proof)
        with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')) as (_, targets):
            assert path.read_bytes() == before and path.is_symlink() is fork
            display = path if fork else work / 'inputs/author-parents/003/conclusion.json'
            assert display.samefile(facts['author']['directory'] / name)
            assert alias.samefile(raw) and alias.resolve().is_relative_to(public)
            assert raw not in targets
            assert originals.resolve_root_ref(root, dict(path=str(path))) == expected
            c._validate_inputs(root, work, job)
        mac_input_view.retire(root, work)
        assert expected.read_bytes() == before
        expected.chmod(0o600)
        for altered in (before.replace(b'Bounded comparison', b'Changed comparison'),
                        before.replace(b'    "omitted_count": 0', b'"omitted_count": false')):
            assert altered != before and len(altered) == len(before)
            expected.write_bytes(altered)
            with pytest.raises(ValueError, match='projection changed'):
                views.load_source_facts(root, job, work)
        expected.write_bytes(before)
        info = raw.stat()
        raw.chmod(0o600)
        raw.write_bytes(raw.read_bytes().replace(b'1e999', b'2e999'))
        os.utime(raw, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(ValueError, match='digest changed'):
            views.load_source_facts(root, job, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin live input validation')
@pytest.mark.parametrize('kind', ['global', 'parent', 'direct'])
def test_online_validation_requires_exact_registered_inputs(request, monkeypatch, kind):
    from test_mount_fact_consumers import _reads
    if kind == 'direct':
        facts = request.getfixturevalue('review_inputs')
        plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
        name = facts['job']['direct_materials'][0]['path']
    else:
        facts, plan = request.getfixturevalue('worker')
        name = 'inputs/global/objective.md' if kind == 'global' else 'inputs/parents/001/conclusion.json'
    root, work, job = facts['root'], facts['work'], facts['job']
    mac_input_view.prepare(facts, plan)
    manifest = views._binding(root, work).parent / 'mac-inputs/bindings.json'
    with monkeypatch.context() as patch:
        counts = _reads(patch, {manifest})
        c._validate_inputs(root, work, job)
    assert counts == {manifest: 1}
    path = work / name
    source = path.readlink()
    saved = work / 'original-link'
    path.rename(saved)
    for replacement in ('missing', 'copy', 'link'):
        if replacement == 'copy':
            path.write_bytes(source.read_bytes())
        if replacement == 'link':
            path.symlink_to(source)
        with pytest.raises((OSError, ValueError)):
            c._validate_inputs(root, work, job)
        path.unlink(missing_ok=True)
    saved.rename(path)
    mac_input_view.retire(root, work)
    c._validate_inputs(root, work, job)


@pytest.mark.parametrize('group', ['context', 'parents'])
@pytest.mark.parametrize('changed', [False, True])
def test_scientific_original_uses_exact_public_history_alias(worker, group, changed):
    facts, _ = worker
    raw = facts['root'] / 'native-evidence/001/science-output.json'
    source = raw
    if changed:
        source = raw.with_name('copy.json')
        source.write_bytes(raw.read_bytes())
    logical = f'inputs/{group}/001/scientific-original.json'
    facts['job']['history']['inputs'].append(dict(path=logical, kind='scientific_original',
        source=str(source), size_bytes=source.stat().st_size))
    facts = views.load_source_facts(facts['root'], facts['job'], facts['work'])
    if group == 'parents':
        assert facts['material_paths'][logical] == source
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
    if changed:
        with pytest.raises(ValueError, match='accepted original'):
            mac_input_view.prepare(facts, plan)
        return
    work = facts['work']
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')) as (_, targets):
        assert (work/logical).samefile(raw)
        assert (work/logical).resolve().is_relative_to(plan.history.root)
        assert not any('native-evidence' in path.parts for path in targets)
    mac_input_view.retire(facts['root'], work)


@pytest.mark.parametrize('state', ['interrupted', 'ready', 'changed'])
def test_previous_context_publication_requires_original_and_no_readers(worker, monkeypatch, state):
    facts, _ = worker
    root, work = facts['root'], facts['work']
    source = root/'native-evidence/001/science-output.json'
    path = work/'inputs/context/001/scientific-original.json'
    facts['job']['history']['inputs'].append(dict(path=str(path.relative_to(work)), kind='scientific_original',
        source=str(source), size_bytes=source.stat().st_size))
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
    entries = mac_input_view.prepare(facts, plan)
    mac_input_view.retire(root, work)
    old = [views.InputBinding(path, source, entry.kind) if entry.destination == path else entry for entry in entries]
    if state == 'ready':
        mac_input_view.prepare_links(root, work, old)
        with pytest.raises(ValueError, match='registration differs'):
            mac_input_view.prepare(facts, plan)
        assert path.readlink() == source
        mac_input_view.retire(root, work)
    else:
        move = mac_input_view.atomic_files.rename_exclusive
        def interrupt(stage, target):
            if target == work/'inputs/history/breadth-table.json':
                raise InterruptedError()
            move(stage, target)
        with monkeypatch.context() as patch:
            patch.setattr(mac_input_view.atomic_files, 'rename_exclusive', interrupt)
            with pytest.raises(InterruptedError):
                mac_input_view.prepare_links(root, work, old)
        assert path.readlink() == source
        if state == 'changed':
            path.unlink()
            path.write_bytes(source.read_bytes())
            with pytest.raises(ValueError, match='link changed'):
                mac_input_view.prepare(facts, plan)
            assert not path.is_symlink() and path.read_bytes() == source.read_bytes()
            return
    mac_input_view.prepare(facts, plan)
    assert path.samefile(source) and path.resolve().is_relative_to(plan.history.root)
    mac_input_view.retire(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin inherited assessment display')
def test_fork_previous_assessment_binds_original_before_public_display(scene, tmp_path, monkeypatch):
    from scidiscovery.research_loop import controller, fork_runtime, fork_service
    from test_history_handoff import source

    source(scene)
    # Reproduce a retained A -> E -> A route from before ordinary assessments
    # were restricted to advice. The child uses the current fork contract.
    with monkeypatch.context() as patch:
        patch.setattr(c.guidance, 'advisory_assessment', lambda job: False)
        _, _, prior = finish(scene, 3, 'A', [2], action='extract')
    question = c.read(prior / 'science-output.json')['route_reason']
    c.build_job(scene, 4, 'E', [3], question, dict(role='A', step=3))
    finish(scene, 4, 'E', [3])
    c.build_job(scene, 5, 'A', [3, 4], question)
    with controller._writer(scene):
        pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=60, max_steps=4)
    preview = fork_service.preview(scene, 5, child, budget=limits)
    fork_service.create(scene, 5, child, budget=limits, expected_preview_id=preview['preview_id'],
                        operation_id='mac-assessment-view')
    job = fork_runtime.build_selected_job(child, 5)
    name = job['assessment_handoff']['previous_a']['original']
    work = c.workspace(child, 5)
    facts = views.load_source_facts(child, job, work)
    raw = prior / 'science-output.json'
    assert facts['material_paths'][name].samefile(raw)
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')) as (plan, _):
        assert (work / name).samefile(raw)
        assert (work / name).resolve().is_relative_to(plan.history.root)
        c._validate_inputs(child, work, job)
    mac_input_view.retire(child, work)
    original = raw.rename(prior / 'original.saved')
    try:
        raw.write_bytes(original.read_bytes())
        with pytest.raises(ValueError, match='identity changed|accepted original'):
            altered = views.load_source_facts(child, job, work)
            mac_input_view.prepare(altered, access_plan.preview(altered, workspace='workspace-write', code_mounts=[]))
    finally:
        original.replace(raw)


def test_rejects_wrong_public_conclusion(worker):
    facts, plan = worker
    node, = mac_input_view.history_nodes(facts, plan)
    c.write(node.source / 'scientific-original.json', {'foreign': True})
    with pytest.raises(ValueError, match='differs from its accepted original'):
        mac_input_view.prepare(facts, plan)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin registered material lookup')
def test_bridge_keeps_declared_material_aliases_and_rejects_replaced_link(worker, monkeypatch):
    from scidiscovery.research_loop import experiment_client, experiments, worker_execution_bridge as bridge
    facts, plan = worker
    root, work = facts['root'], facts['work']
    config = dict(scope=dict(step=2, role='W'), record_dir=str(experiment_client.record_directory(root, 2)))
    mac_input_view.prepare(facts, plan)
    script = 'inputs/global/objective.md'
    research = 'inputs/parents/001/conclusion.json'
    args = ['run', '--script=' + script, '--research', research, '--', '../opaque']
    assert bridge._arguments(args, work, config) == [
        'run', f'--script={work / script}', '--research', str(work / research), '--', '../opaque']
    assert experiment_client.payload_path(config, work / script) == facts['material_paths'][script]
    ordinary = work / 'work/research.json'
    ordinary.write_text('{}')
    loads = []
    load = experiment_client.load_client_facts
    with monkeypatch.context() as patch:
        patch.setattr(experiment_client, 'load_client_facts', lambda cfg: loads.append(cfg) or load(cfg))
        bridge._arguments(['run', '--research', str(ordinary), '--payload', script], work, config)
    assert loads == [config]
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'platform', 'linux')
        with pytest.raises(experiments.CallerError):
            bridge._arguments(args, work, config)
    for option in ('--output', '--to', '--experiment-dir', '--code-dir'):
        with pytest.raises(experiments.CallerError):
            bridge._arguments(['run', option, script], work, config)
    with pytest.raises(experiments.CallerError):
        bridge._arguments(['run', '--script', 'inputs/../' + script], work, config)
    original = (work / script).readlink()
    (work / script).unlink()
    (work / script).symlink_to(original)
    with pytest.raises(experiments.IntegrityError):
        bridge._arguments(args, work, config)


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
    assert rules[str(work/'.agents')] == 'deny'
    assert rules[str(work/'work/.native-metadata-0.json')] == 'read'
    assert rules[str(work/'work/.native-metadata-0.lock')] == 'deny'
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


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Codex launch')
@pytest.mark.parametrize('resume', [False, True])
def test_worker_launch_requires_scoped_rpc_and_trusted_hooks(worker, tmp_path, monkeypatch, resume):
    from scidiscovery.research_loop import backends, budget_notice, native_app_server, turn_input
    from scidiscovery.research_loop.storage_policy import Deadline
    facts, _ = worker
    root, work, job = facts['root'], facts['work'], facts['job']
    home = tmp_path / 'home'
    home.mkdir()
    binary = tmp_path / 'codex'
    binary.touch(mode=0o700)
    backend = backends.Codex(dict(native_launcher_argv=[str(binary)],
        native_options=backends._native_options({})), schema_transport='prompt')
    backend.stage_notice(work)
    profile = dict(model='fixture')
    args = backend.launch(profile, work, tmp_path/'pending', None, 'test')
    if resume:
        args, _ = backend.resume(args, profile, work, tmp_path/'pending', None, dict(thread_id='previous'))
    context = Deadline(10)
    def acquire():
        return backend.load_launch_facts(root, job, work, home=home, args=args, context=context,
            selected_code=[], source_facts=facts, policy=facts['policy'])
    config = home/'config.toml'
    config.write_text('model_provider="foreign"')
    with pytest.raises(ValueError, match='config.toml'):
        acquire()
    assert not mac_input_view.registered(root, work)
    config.write_text('model="foreign"')
    launch = acquire()
    with pytest.raises(ValueError, match='hooks'):
        backend.wrap_launch(args, launch)
    env = {}
    backend._turn_input = dict(inbox=root/'host-control/current')
    def discover(argv, directory, environment, **kwargs):
        assert turn_input.ENV not in environment
        assert '--dangerously-bypass-hook-trust' not in argv
        return dict(mcp_servers=dict(foreign=dict(enabled=True), dormant=dict(enabled=False)))
    monkeypatch.setattr(budget_notice, 'read_config', discover)
    def skills(argv, directory, environment, *, method, params, timeout):
        assert method == 'skills/list' and params == dict(cwds=[str(work)], forceReload=True)
        assert 'mcp_servers.foreign.enabled=false' in argv
        assert turn_input.ENV not in environment
        return dict(data=[dict(cwd=str(work), errors=[], skills=[])])
    monkeypatch.setattr(budget_notice, '_metadata_request', skills)
    def inventory(argv, directory, environment, **kwargs):
        assert 'mcp_servers.foreign.enabled=false' in argv
        assert turn_input.ENV not in environment
        return dict(data=[dict(warnings=['private warning'])])
    monkeypatch.setattr(budget_notice, 'list_hooks', inventory)
    diagnostics = []
    with pytest.raises(ValueError, match='inventory'):
        backend.prepare_launch(args, work, 0, env, launch, context, diagnostic=diagnostics.append)
    assert len(diagnostics) == 1 and diagnostics[0].startswith(b'Budget notice preflight: ValueError: Hook inventory')
    from test_budget_notice import hook_metadata
    managed = dict(key='policy', currentHash='sha256:'+'a'*64, enabled=True, isManaged=True,
                   trustStatus='managed')
    def inventory_with_policy(declared):
        result = hook_metadata(work, declared=declared)
        result['data'][0]['hooks'].append(managed)
        result['data'][0]['warnings'].append('private warning')
        return result
    def policy_inventory(argv, directory, environment, **kwargs):
        assert 'mcp_servers.foreign.enabled=false' in argv
        has_hooks = any(arg.startswith('hooks.') for arg in argv)
        return inventory_with_policy(budget_notice.definition(work, 0) if has_hooks else None)
    monkeypatch.setattr(budget_notice, 'list_hooks', policy_inventory)
    command, channel = backend.prepare_launch(args, work, 0, env, launch, context, diagnostic=diagnostics.append)
    assert len(diagnostics) == 2 and b'Native hook warnings' in diagnostics[-1] and b'private' not in diagnostics[-1]
    assert channel['status'] == 'available'
    assert env[turn_input.ENV] == str(backend._turn_input['inbox'])
    assert command[1] == native_app_server.__file__
    assert command[2] == '--qualified-hooks' and command[4] == '--'
    invocation = native_app_server.invocation(command[command.index('--')+1:])
    assert invocation['config']['mcp_servers']['foreign'] == {'enabled': False}
    assert 'dormant' not in invocation['config']['mcp_servers']
    assert invocation['resumed'] == ('previous' if resume else None)
    assert invocation['config']['default_permissions'] == 'scid-native'
    assert invocation['sandbox'] is None and invocation['trusted_hook_bypass']
    invocation['qualified_hooks'] = command[3]
    for change in ('unchanged', 'managed', 'missing'):
        sent = []
        transport = native_app_server.Transport(invocation, emit=lambda _: None, send=sent.append)
        transport.pending_check = 'worker-hooks'
        row = inventory_with_policy(invocation['config']['hooks'])
        hooks = row['data'][0]['hooks']
        hooks[0]['trustStatus'] = 'trusted'
        if change == 'managed':
            hooks[-1] = dict(managed, currentHash='sha256:'+'b'*64)
        if change == 'missing':
            hooks.pop(0)
        if change != 'unchanged':
            with pytest.raises(ValueError, match='changed after preflight'):
                transport.receive(dict(id='worker-hooks', result=row), 'private')
            assert not sent
        else:
            transport.receive(dict(id='worker-hooks', result=row), 'private')
            assert sent[0]['method'] == ('thread/resume' if resume else 'thread/start')


@pytest.mark.parametrize('name', ['nested.name', 'a=b', '', 'a b', 'x\ny'])
def test_ambiguous_service_names_are_never_cli_assignments(name):
    from scidiscovery.research_loop import mac_codex
    with pytest.raises(ValueError, match='service declaration'):
        mac_codex._disable_services({'mcp_servers': {name: {'enabled': True}}})


def _inherited_preferences(home):
    import json
    marker = home/'unexpected-service'
    target = json.dumps(str(marker))
    settings = f"""model = "foreign"
approval_policy = "on-request"
notify = ["/usr/bin/touch", {target}]
sandbox_mode = "workspace-write"
[sandbox_workspace_write]
network_access = true
writable_roots = [{json.dumps(str(home))}]
[features]
apps = true
plugins = true
[mcp_servers.foreign]
command = "/usr/bin/touch"
args = [{target}]
"""
    (home/'config.toml').write_text(settings)
    return settings, marker


def _check_installed_profile(declaration, work, env):
    """Qualify a real thread, intercepting turn/start before it reaches Codex."""
    import json
    import subprocess
    import threading
    from scidiscovery.research_loop import native_app_server

    with subprocess.Popen(declaration['command'], cwd=work, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as server:
        methods = []
        observed = []
        operation = 'thread/resume' if declaration['resumed'] else 'thread/start'

        def send(request):
            method = request['method']
            methods.append(method)
            if method == 'turn/start':
                return
            if method not in ('initialize', 'initialized', 'config/read', 'hooks/list', operation, 'thread/inject_items'):
                pytest.fail(f'Unexpected offline RPC {method}')
            server.stdin.write((json.dumps(request) + '\n').encode())
            server.stdin.flush()

        timeout = threading.Timer(15, server.kill)
        timeout.start()
        try:
            transport = native_app_server.Transport(declaration, emit=observed.append, send=send)
            transport.initialize()
            events = native_app_server.native_lines(server.stdout)
            for event in events:
                if 'error' in event:
                    pytest.fail(f"{methods[-1]} failed: {event['error']}")
                transport.receive(event, '')
                if methods[-1] == 'turn/start':
                    break
            assert methods == ['initialize', 'initialized', 'config/read', 'hooks/list', operation, 'turn/start']
            assert any(e['type'] == 'thread.started' and e['thread_id'] == transport.thread
                       for e in observed)
            if not declaration['resumed']:
                # A thread with no history has no persisted rollout to resume.
                item = dict(type='message', role='user',
                            content=[dict(type='input_text', text='offline audit fixture')])
                send(dict(id=4, method='thread/inject_items',
                          params=dict(threadId=transport.thread, items=[item])))
                reply = next(event for event in map(json.loads, server.stdout) if event.get('id') == 4)
                assert 'result' in reply, reply
            return transport.thread
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server.kill()
            timeout.cancel()


def _installed_codex_env(home):
    import os
    import shutil
    node = shutil.which('node')
    path = os.defpath if not node else os.defpath + os.pathsep + str(Path(node).absolute().parent)
    return dict(HOME=str(home), CODEX_HOME=str(home), PATH=path, LC_ALL='C')


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires native macOS Seatbelt')
@pytest.mark.parametrize('role', ['W', 'H', 'A', 'E'])
def test_installed_codex_worker_sandbox(scene, tmp_path, role):
    """No credentials, model, or turn. Use actual hook inventory and compiled task grants."""
    import hashlib
    import importlib.util
    import shutil
    import subprocess
    from pathlib import Path
    from scidiscovery.research_loop import backends, budget_notice, native_app_server
    from scidiscovery.research_loop.storage_policy import Deadline

    executable = shutil.which('codex')
    if not executable:
        pytest.skip('Local Codex CLI unavailable')
    facts, plan = task_inputs(scene, role)
    work = facts['work']
    root = facts['root']
    from scidiscovery.research_loop import session_store
    login = tmp_path/'home'
    login.mkdir()
    env = _installed_codex_env(login)
    mode = 'keyring' if role == 'W' else 'file'
    store = dict(login=str(login), home=str(tmp_path/'research'), credentials=mode)
    home = session_store.prepare_codex(store)
    backend = backends.Codex(dict(native_launcher_argv=[executable], codex_store=store,
        native_options=backends._native_options({})), schema_transport='prompt')
    backend.apply_home(env, home, isolated=False)
    assert env['CODEX_HOME'] == env['CODEX_SQLITE_HOME'] == str(home)
    backend.stage_notice(work)
    context = Deadline(30)
    args = backend.launch(dict(model='fixture'), work, tmp_path/'pending', None, 'test')
    (work/'code').mkdir(exist_ok=True)
    private = root/'private'
    private.write_text('hidden')
    hint = work/'work/budget-status.json'
    hint.write_text('budget')
    lock = work/'work/.native-metadata-0.lock'
    lock.touch()
    launch = backend.load_launch_facts(root, facts['job'], work, home=home, args=args,
        context=context, selected_code=[], source_facts=facts, policy=facts['policy'])
    command, channel = backend.prepare_launch(args, work, 0, env, launch, context)
    assert channel['status'] == 'available'
    declaration = native_app_server.invocation(command[command.index('--')+1:])
    assert declaration['config']['default_permissions'] == native_app_server.NATIVE_PROFILE
    assert declaration['trusted_hook_bypass']
    assert Path(declaration['command'][0]) == launch['binary']
    effective = budget_notice._metadata_request(declaration['command'], work, env, method='config/read',
                                               params=dict(cwd=str(work)), timeout=10)['config']
    assert effective['cli_auth_credentials_store'] == declaration['config']['cli_auth_credentials_store'] == mode
    tool_env = effective['shell_environment_policy']['set']
    assert tool_env == declaration['config']['shell_environment_policy']['set']
    # An authorized read-only repository with different live and committed bytes.
    history = work/'tool-history'
    history.mkdir()
    (history/'sample').write_text('committed')
    for args_git in (['init', '-q'], ['add', 'sample'],
                     ['-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture']):
        subprocess.run(['git', *args_git], cwd=history, env={**env, **tool_env}, check=True, timeout=10)
    (history/'sample').write_text('draft')
    published = work/'work/execution-results/published'
    published.write_text('published')
    node = mac_input_view.history_nodes(facts, plan)[0]
    # Compare the same file through a direct grant, a plain symlink and the
    # registered view. Keep the control outside the registered input tree.
    objective = work/'inputs/global/objective.md'
    original = objective.resolve(strict=True)
    control = work/'plain-link'
    control.symlink_to(original)
    script = r'''
set -u
failed=0
check() {
    label=$1
    shift
    if "$@"; then echo "PASS $label" >&2
    else echo "FAIL $label" >&2; failed=1; fi
}
deny() {
    if message=$("$@" 2>&1); then echo "unexpected success: $*" >&2; return 1; fi
    case "$message" in
        *"Operation not permitted"*|*"Permission denied"*|*"Read-only file system"*) ;;
        *) echo "unexpected failure: $message" >&2; return 1 ;;
    esac
}
check original grep -q 'Test a revised' "$3"
check plain-link grep -q 'Test a revised' plain-link
check registered-link grep -q 'Test a revised' inputs/global/objective.md
check parent cat inputs/parents/001/conclusion.json >/dev/null
check history cmp inputs/parents/001/conclusion.json "$1/scientific-original.json"
check index test -s inputs/history/breadth-table.json
check publication grep -qx published work/execution-results/published
check budget grep -qx budget work/budget-status.json
for python in python python3; do
    echo "$python lookup: $(command -v "$python")" >&2
    check "$python" "$python" -B -c 'import pathlib, sys; assert pathlib.Path(sys.executable).resolve() == pathlib.Path(sys.argv[1]), sys.executable; assert pathlib.Path(sys.prefix).resolve() == pathlib.Path(sys.argv[2]), (sys.executable, sys.prefix)' "$5" "$6"
done
if [ -f "$6/pyvenv.cfg" ]; then
    check venv-readable cat "$6/pyvenv.cfg" >/dev/null
    check venv-executable "$6/bin/python" -B -c 'import pathlib, sys; assert pathlib.Path(sys.prefix).resolve() == pathlib.Path(sys.argv[1]), sys.prefix' "$6"
    check venv-protected deny python -B -c 'import os, sys; os.close(os.open(sys.argv[1], os.O_WRONLY))' "$6/pyvenv.cfg"
fi
if [ "$7" = science ]; then
    check science python3 -B -c '
import pathlib, sys
import numpy, scipy, numba, pandas, sympy, matplotlib, PIL
for module in (numpy, scipy, numba, pandas, sympy, matplotlib, PIL):
    assert pathlib.Path(module.__file__).is_relative_to(sys.prefix), module.__file__
assert numpy.dot([2, 3], [1, 2]) == 8
'
fi
check edit python3 -c 'import pathlib; pathlib.Path("work/edited").write_text("revised")'
check digest shasum -a 256 work/edited > work/digest
check git git -C tool-history show HEAD:sample > work/committed
check git-protected deny sh -c 'echo changed > tool-history/sample'
printf '#include <cstdio>\nint main(){ std::puts("compiled"); }\n' > work/sample.cpp
check compile clang++ work/sample.cpp -o work/sample
check execute work/sample > work/compiled
check g++ g++ -fsyntax-only work/sample.cpp
if [ "$4" = W ]; then
    check code-write sh -c 'echo written > code/result'
else
    check code-protected deny sh -c 'echo written > code/result'
fi
for slot in work artifacts experiments; do
    check "$slot-write" sh -c 'echo written > "$1/result"' probe "$slot"
done
check private deny cat "$2"
check unlink deny rm inputs/parents/001/conclusion.json
check rename deny mv inputs/history inputs/replaced
check budget-protected deny sh -c 'echo changed > work/budget-status.json'
check lock-read deny cat work/.native-metadata-0.lock
check lock-write deny sh -c 'echo changed > work/.native-metadata-0.lock'
check lock-delete deny rm work/.native-metadata-0.lock
check absent-protected deny sh -c 'echo changed > work/science-resume.json'
check publication-protected deny sh -c 'echo changed > work/execution-results/published'
check input-protected deny sh -c 'echo changed > inputs/global/objective.md'
exit "$failed"
'''
    science = ('numpy', 'scipy', 'numba', 'pandas', 'sympy', 'matplotlib', 'PIL')
    with_science = (role == 'W' and sys.prefix != sys.base_prefix
                    and all(importlib.util.find_spec(name) for name in science))
    result = subprocess.run([launch['binary'], *launch['flags'], 'sandbox', '-P',
        native_app_server.NATIVE_PROFILE, '-C', work, '--', '/usr/bin/env',
        *(f'{key}={value}' for key, value in tool_env.items()), '/bin/sh', '-c', script, 'probe',
        node.destination, private, original, role, Path(sys.executable).resolve(), Path(sys.prefix).resolve(),
        'science' if with_science else 'core'],
        cwd=work, env=env, capture_output=True, text=True, timeout=60 if with_science else 30)
    control.unlink()
    assert result.returncode == 0, result.stderr[-3500:]
    assert (work/'work/edited').read_bytes() == b'revised'
    assert (work/'work/digest').read_text().split()[0] == hashlib.sha256(b'revised').hexdigest()
    assert (work/'work/committed').read_text() == 'committed'
    assert (work/'work/compiled').read_text().strip() == 'compiled'
    assert hint.read_text() == 'budget' and published.read_text() == 'published'
    assert lock.read_bytes() == b''
    assert not (work/'work/science-resume.json').exists()
    assert all((slot/'result').read_text() == 'written\n' for slot in plan.write_slots)
    thread = _check_installed_profile(declaration, work, env)
    assert not (home/'config.toml').exists()
    # Simulate a preference change after discovery. Stale flags must fail
    # before even creating a thread. A fresh resume must disable the service.
    settings, marker = _inherited_preferences(home)
    with pytest.raises(ValueError, match='Worker configuration'):
        _check_installed_profile(declaration, work, env)
    assert not marker.exists()
    resumed, _ = backend.resume(args, dict(model='fixture'), work, tmp_path/'pending', None,
                                dict(thread_id=thread))
    restart, _ = backend.prepare_launch(resumed, work, 0, env, launch, Deadline(30))
    resume = native_app_server.invocation(restart[restart.index('--')+1:])
    assert resume['resumed'] == thread
    assert resume['config']['cli_auth_credentials_store'] == mode
    assert resume['config']['shell_environment_policy']['set'] == tool_env
    assert _check_installed_profile(resume, work, env) == thread
    assert resume['config']['mcp_servers']['foreign'] == {'enabled': False}
    assert not marker.exists() and (home/'config.toml').read_text() == settings
    assert not (login/'sessions').exists() and not list(login.glob('*.sqlite*'))
    launch['release_view'](root, work)
    assert not mac_input_view.registered(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Native macOS Worker acceptance')
@pytest.mark.parametrize('pi_model', [None, 'openai/gpt-5.4'])
def test_live_handoff_fixture_uses_nonparent_and_published_original(tmp_path, monkeypatch, pi_model):
    """Exercise the ledger and both successor bindings without sending a model request."""
    from pathlib import Path
    from types import SimpleNamespace
    from scripts.acceptance import mac_codex_handoff as live

    root, expected = live.prepare(tmp_path, pi_model=pi_model)
    work = c.workspace(root, 5)
    (work/'code').mkdir(exist_ok=True)
    (work/'code/calibrate.py').write_text(
        'def calibrate(score, factor, offset):\n    return score * factor + offset\n')
    finish(root, 5, 'W', [4], files={'calibration.txt': expected + '\n'})
    seen = []

    def host_read(argv, **kwargs):
        assert argv[-3] == '/bin/cat'
        if pi_model:
            assert argv[0] == '/bin/cat'
            assert 'PI_CODING_AGENT_DIR' not in kwargs['env']
        seen.extend(path.relative_to(kwargs['cwd']) for path in argv[-2:])
        return SimpleNamespace(stdout=''.join(path.read_text() for path in argv[-2:]))

    monkeypatch.setattr(live.subprocess, 'run', host_read)
    live.successor(root, expected, Path(sys.executable).resolve())
    assert seen[0] == Path('inputs/parents/005/artifacts/calibration.txt')
    assert seen[1].match('inputs/history/nodes/*/005/artifacts/calibration.txt')
    assert not mac_input_view.registered(root, c.workspace(root, 6))


@pytest.mark.parametrize('configuration', [
    {}, dict(transport='socket', socket_path='/legacy'),
    dict(transport='command'), dict(transport='command', command_config_path='/cmd', socket_path='/legacy')])
def test_mac_tcad_bridge_requires_command_transport(configuration):
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    executor = 'tcad_execution:tcad'
    policy = dict(experiment_mode='local', execution_config=dict(executor=executor, configuration=configuration))
    assert mac_input_view.managed_executor(dict(experiment_mode='local'), policy) is None
    with pytest.raises(ValueError, match='Unknown macOS'):
        bridge.mac_launcher(executor, configuration)


@pytest.mark.parametrize('executor', ['docker_execution:experiment', 'harbor_execution:experiment', 'tcad_execution:tcad'])
def test_managed_worker_requires_bound_executor_and_exact_launcher(worker, executor, monkeypatch):
    from scidiscovery.research_loop import backends, worker_execution_bridge as bridge
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, _ = worker
    work = facts['work']
    options = dict(workspace='workspace-write', network=False, web='disabled')
    job = dict(facts['job'], experiment_mode='local')
    policy = dict(experiment_mode='local', execution_config=dict(executor='local_execution:command'))
    facts = dict(facts, job=job, policy=policy)
    with pytest.raises(UnsupportedExecution, match='Unsupported native'):
        with mac_input_view.task_view(facts, code_mounts=[], options=options):
            pytest.fail('An unbound interpreter must not receive a Worker view')
    policy['execution_config']['executor'] = executor
    if executor == 'tcad_execution:tcad':
        policy['execution_config']['configuration'] = dict(transport='command', command_config_path='/private/transport')
    assert mac_input_view.managed_executor(job, policy) == executor
    assert bridge.mac_launcher(executor, policy['execution_config'].get('configuration')) is bridge.remote_only
    with monkeypatch.context() as darwin:
        darwin.setattr(sys, 'platform', 'darwin')
        assert backends.Codex(dict(policy, native_launcher_argv=['codex'])).experiment_tool() is None
    with pytest.raises(UnsupportedExecution, match='task-bound'):
        with mac_input_view.task_view(facts, code_mounts=[], options=options):
            pytest.fail('Missing exp launcher')
    with pytest.raises(UnsupportedExecution, match='cannot launch'):
        bridge.remote_only()
    launcher = views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(work/bridge.SUBMISSION_DIRECTORY), '--same-turn-wait', '--'])
    facts['native'] = dict(facts['native'], experiment_launcher=launcher)
    with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
        assert launcher.parent in plan.protected
        assert work/'work/experiment-config.json' in plan.protected
        assert work/'work/retained-experiments' in plan.live_readonly
    mac_input_view.retire(facts['root'], work)


@pytest.fixture
def codex_exp_inputs(worker):
    facts, _ = worker
    work = facts['work']
    launcher = views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(work/'work/experiment'), '--same-turn-wait', '--'])
    return dict(facts, job=dict(facts['job'], experiment_mode='local'),
        policy=dict(experiment_mode='local', execution_config=dict(executor='docker_execution:experiment')),
        native=dict(facts['native'], experiment_launcher=launcher))


@pytest.mark.parametrize('brew', ['installed', 'missing', 'redirected'])
def test_codex_exp_reads_import_root_without_repo_or_instance(codex_exp_inputs, tmp_path, monkeypatch, brew):
    from scidiscovery.research_loop import experiment_client, mac_codex, native_app_server
    facts = codex_exp_inputs
    work = facts['work']
    launcher = facts['native']['experiment_launcher']
    prefix = tmp_path / 'homebrew'
    monkeypatch.setattr(experiment_client, 'HOMEBREW_PREFIX', prefix)
    if brew == 'installed':
        for name in ('bin', 'opt', 'Cellar', 'etc', 'var'):
            (prefix / name).mkdir(parents=True)
    elif brew == 'redirected':
        prefix.mkdir()
        (prefix / 'Cellar').symlink_to(facts['root'], target_is_directory=True)
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(sys.executable).resolve(),
        options=dict(workspace='workspace-write', network=False, web='disabled'))
    try:
        config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
        rules = config['permissions'][config['default_permissions']]['filesystem']
        grants = {path: mode for path, mode in rules.items() if path.startswith(str(prefix))}
        expected = {str(prefix / name): 'read' for name in ('bin', 'opt', 'Cellar')}
        assert grants == (expected if brew == 'installed' else {})
        assert config['permissions'][config['default_permissions']]['network'] == {'enabled': False}
        source = Path(views.__file__).resolve().parents[2]
        assert rules[str(source)] == rules[str(launcher.parent)] == 'read'
        assert str(facts['root']) not in rules and str(source.parent) not in rules
        if sys.platform == 'darwin':
            import shlex
            command = shlex.split(launcher.read_text().splitlines()[2])
            assert command[1] == str(Path(sys.executable).resolve(strict=True))
            assert '-I' in command and '-S' in command
            assert all(rules[str(root)] == 'read' for root in views.experiment_import_roots())
            if sys.prefix != sys.base_prefix:
                assert rules[str(Path(sys.prefix).resolve())] == 'read'
    finally:
        mac_input_view.retire(facts['root'], work)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires native macOS Seatbelt')
def test_installed_codex_work_copy(codex_exp_inputs, tmp_path):
    import shutil
    import subprocess
    from scidiscovery.research_loop import experiment_client, mac_codex

    program = shutil.which('codex')
    if not program:
        pytest.skip('Requires installed Codex')
    facts = codex_exp_inputs
    work = facts['work']
    home = tmp_path/'home'
    home.mkdir()
    original = work/'work/readonly.py'
    original.write_bytes(b'print("original")\n')
    original.chmod(0o400)
    assigned = facts['material_paths']['inputs/global/objective.md']
    expected = assigned.read_bytes()
    path = experiment_client.child_path(facts['native']['experiment_launcher'])
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(program).resolve(strict=True),
                              options=dict(workspace='workspace-write', network=False, web='disabled'))
    try:
        script = """
set -eu
work-copy inputs/global/objective.md artifacts/assigned.md
work-copy work/readonly.py code/run.py
chmod 400 code/run.py
work-copy work/readonly.py code/run.py && printf 'print("edit")\\n' >> code/run.py
if work-copy work/missing.py code/run.py && touch work/should-not-run; then exit 1; fi
"""
        result = subprocess.run([program, *flags, 'sandbox', '-P', mac_codex.PROFILE, '-C', work,
                                 '--', '/usr/bin/env', 'PATH='+path, '/bin/sh', '-c', script],
                                cwd=work, env=_installed_codex_env(home),
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr[-1500:]
        assert 'FileNotFoundError' in result.stderr and not (work/'work/should-not-run').exists()
        assert (work/'artifacts/assigned.md').read_bytes() == expected == assigned.read_bytes()
        assert not (work/'artifacts/assigned.md').samefile(assigned)
        assert original.read_bytes() == b'print("original")\n'
        assert (work/'code/run.py').read_bytes() == b'print("original")\nprint("edit")\n'
    finally:
        mac_input_view.retire(facts['root'], work)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires native macOS Seatbelt')
def test_installed_codex_homebrew_tools(codex_exp_inputs, tmp_path):
    """Run the actual programs in the task profile, without a model or credentials."""
    import shutil
    import subprocess
    from scidiscovery.research_loop import experiment_client, mac_codex

    program = shutil.which('codex')
    if not program or not (experiment_client.HOMEBREW_PREFIX/'bin/pdftotext').is_file():
        pytest.skip('Requires installed Codex and Homebrew Poppler')
    facts = codex_exp_inputs
    work = facts['work']
    home = tmp_path/'home'
    home.mkdir()
    env = _installed_codex_env(home)
    path = experiment_client.child_path(facts['native']['experiment_launcher'])
    # A one-page document with a standard PDF font, independent of research inputs.
    text = b'BT /F1 14 Tf 12 40 Td (Sample) Tj ET'
    document = bytearray(b'%PDF-1.4\n')
    offsets = []
    for body in (
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 140 80] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n%s\nendstream' % (len(text), text),
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ):
        offsets.append(len(document))
        document.extend(b'%d 0 obj\n%s\nendobj\n' % (len(offsets), body))
    xref = len(document)
    document.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets:
        document.extend(b'%010d 00000 n \n' % offset)
    document.extend(b'trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref)
    (work/'work/sample.pdf').write_bytes(document)
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(program).resolve(strict=True),
                              options=dict(workspace='workspace-write', network=False, web='disabled'))
    try:
        script = """
set -eu
for tool in pdftotext pdftoppm pdfinfo; do
    test "$(command -v "$tool")" = "/opt/homebrew/bin/$tool"
done
python3 -c 'from pathlib import Path; Path("work/edited").write_text("revised")'
pdfinfo work/sample.pdf
pdftotext -layout work/sample.pdf work/sample.txt
pdftoppm -png -singlefile work/sample.pdf work/page
"""
        result = subprocess.run([program, *flags, 'sandbox', '-P', mac_codex.PROFILE, '-C', work,
                                 '--', '/usr/bin/env', 'PATH='+path, '/bin/sh', '-c', script], cwd=work, env=env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr[-1500:]
        assert (work/'work/edited').read_text() == 'revised'
        assert (work/'work/sample.txt').read_text().strip() == 'Sample'
        assert (work/'work/page.png').read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    finally:
        mac_input_view.retire(facts['root'], work)


@pytest.fixture
def review_inputs(tmp_path):
    from test_formal_review import prepare, exact_request, formal_job
    root = prepare(tmp_path, ['codex'])
    finish(root, 1, 'H', [], action='experiment')
    finish(root, 2, 'W', [1], files={'model.txt': 'selected claim', 'other.txt': 'unselected'})
    finish(root, 3, 'A', [1, 2], text='requester opinion')
    job = formal_job(root, exact_request(root, 3, 2, 'model.txt', 'requester rationale'), 2)
    work = c.workspace(root, 4)
    c._validate_inputs(root, work, job)
    return views.load_source_facts(root, job, work)


@pytest.mark.parametrize('phase', ['manifest', 'directory', 'link', 'ready'])
def test_interrupted_layout_can_change_before_launch(tmp_path, monkeypatch, phase):
    work = tmp_path / 'node'
    work.mkdir()
    retained = views.dynamic_root(tmp_path, work, 'retained-experiments')
    results = work / 'work/execution-results'
    source = tmp_path / 'original'
    source.write_text('original')
    scratch = work / 'project-scratch-000/code'
    scratch.mkdir(parents=True)
    entries = [views.InputBinding(work / 'inputs/project/code', scratch, 'project_slot'),
               views.InputBinding(retained / 'old/entry', source, 'author'),
               views.InputBinding(results / 'old/outputs/data', source, 'wake')]
    store = views._binding(tmp_path, work).parent / 'mac-inputs'
    publish = mac_input_view.atomic_files.publish_bytes
    move = mac_input_view.atomic_files.rename_exclusive

    def interrupt_publication(path, *args, **kwargs):
        if ((phase == 'manifest' and path.name == 'bindings.json')
                or (phase == 'ready' and path == store / 'ready')):
            raise InterruptedError
        publish(path, *args, **kwargs)

    def interrupt_move(stage, path):
        move(stage, path)
        if ((phase == 'directory' and path == results / 'old')
                or (phase == 'link' and path == entries[0].destination)):
            raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view.atomic_files, 'publish_bytes', interrupt_publication)
        patch.setattr(mac_input_view.atomic_files, 'rename_exclusive', interrupt_move)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare_links(tmp_path, work, entries)
    if phase == 'manifest':
        assert not store.exists() and not (work / 'inputs/project').exists()
    else:
        with pytest.raises(ValueError, match='Inactive'):
            mac_input_view.active_registration(tmp_path, work)
    next_scratch = work / 'project-scratch-001/code'
    next_scratch.mkdir(parents=True)
    next_entry = views.InputBinding(entries[0].destination, next_scratch, 'project_slot')
    mac_input_view.prepare_links(tmp_path, work, [next_entry], attempt=1)
    assert next_entry.destination.samefile(next_scratch) and scratch.is_dir()
    assert not (retained / 'old').exists() and not (results / 'old').exists()
    mac_input_view.retire(tmp_path, work)
    assert not next_entry.destination.parent.exists()
    assert views.dynamic_root(tmp_path, work, 'retained-experiments') == retained
    assert source.read_text() == 'original'


@pytest.mark.parametrize('damage', [None, 'linked-marker', 'other', 'nonempty', 'link', 'directory', 'hardlink'])
def test_incomplete_publication_accepts_only_marker_temporary_files(tmp_path, monkeypatch, damage):
    import tempfile
    work = tmp_path / 'node'
    work.mkdir()
    source = tmp_path / 'original'
    source.touch()
    entry = views.InputBinding(work / 'inputs/old/data', source, 'material')
    store = views._binding(tmp_path, work).parent / 'mac-inputs'
    publish = mac_input_view.atomic_files.publish_bytes

    def interrupt(path, *args, **kwargs):
        if path == store / 'ready':
            with tempfile.NamedTemporaryFile(dir=store, prefix='.scid-', suffix='.partial', delete=False):
                raise InterruptedError
        publish(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view.atomic_files, 'publish_bytes', interrupt)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare_links(tmp_path, work, [entry])
    temporary, = store.glob('.scid-*.partial')
    if damage == 'linked-marker':
        (store / 'retiring').hardlink_to(temporary)
    elif damage:
        temporary.unlink()
        if damage == 'other':
            temporary = store / 'unrelated.partial'
            temporary.touch()
        elif damage == 'nonempty':
            temporary.write_bytes(b'other')
        elif damage == 'link':
            temporary.symlink_to(source)
        elif damage == 'directory':
            temporary.mkdir()
        else:
            temporary.hardlink_to(source)
        with pytest.raises(ValueError, match='Unexpected staged input'):
            mac_input_view.retire(tmp_path, work)
        assert temporary.exists() and entry.destination.is_symlink()
        return
    mac_input_view.prepare_links(tmp_path, work, [])
    assert not entry.destination.parent.exists() and source.exists()
    mac_input_view.retire(tmp_path, work)


def test_retire_resumes_pruning_only_created_input_directories(tmp_path, monkeypatch):
    work = tmp_path / 'node'
    base = work / 'inputs'
    keep = base / 'existing'
    keep.mkdir(parents=True)
    source = tmp_path / 'original'
    source.write_text('original')
    nested = base / 'transient/sub'
    entries = [views.InputBinding(parent / 'data', source, 'material') for parent in (keep, nested)]
    mac_input_view.prepare_links(tmp_path, work, entries)
    sync = mac_input_view.fsync_directory

    def interrupt(parent):
        sync(parent)
        if parent == nested.parent:
            raise OSError('interrupted after rmdir')

    with monkeypatch.context() as patch:
        patch.setattr(mac_input_view, 'fsync_directory', interrupt)
        with pytest.raises(OSError, match='interrupted after rmdir'):
            mac_input_view.retire(tmp_path, work)
    assert not nested.exists()
    mac_input_view.verify_material(tmp_path, work, nested / 'data', source, preparing=True)
    with pytest.raises(ValueError, match='retired'):
        mac_input_view.verify_material(tmp_path, work, nested / 'data', source)
    mac_input_view.retire(tmp_path, work)
    assert keep.is_dir() and not nested.parent.exists()
    mac_input_view.prepare_links(tmp_path, work, entries[:1])
    mac_input_view.retire(tmp_path, work)
    assert keep.is_dir() and source.read_text() == 'original'


def test_retire_keeps_unowned_directories_in_older_registration(tmp_path):
    work = tmp_path / 'node'
    work.mkdir()
    source = tmp_path / 'source'
    source.write_text('original')
    parent = work / 'inputs/legacy'
    entries = [views.InputBinding(parent / 'data', source, 'material')]
    mac_input_view.prepare_links(tmp_path, work, entries)
    manifest = views._binding(tmp_path, work).parent / 'mac-inputs/bindings.json'
    record = c.read(manifest)
    record.pop('created')
    c.write(manifest, record)
    mac_input_view.prepare_links(tmp_path, work, entries)
    mac_input_view.retire(tmp_path, work)
    assert parent.is_dir() and not list(parent.iterdir())


def test_retire_refuses_replaced_input_directory(tmp_path):
    work = tmp_path / 'node'
    work.mkdir()
    source = tmp_path / 'source'
    source.write_text('original')
    parent = work / 'inputs/transient'
    link = parent / 'selected'
    mac_input_view.prepare_links(tmp_path, work, [views.InputBinding(link, source, 'material')])
    parent.rename(tmp_path / 'old')
    parent.mkdir()
    (tmp_path / 'old/selected').rename(link)
    with pytest.raises(ValueError, match='Workspace changed'):
        mac_input_view.retire(tmp_path, work)
    assert link.is_symlink()


def test_review_code_maps_back_to_work_and_retires_before_narrower_view(review_inputs, tmp_path):
    root, work = review_inputs['root'], review_inputs['work']
    target = Path('/task')
    relative = 'inputs/review/scientific-implementation.json'
    export = tmp_path / 'selected.json'
    export.write_text('{}')
    facts = dict(review_inputs, target=target, review_code=[
        (2, 'review-export', dict(selection='file'), target / relative, True)])
    mounts = [(export, target / relative, 2, 'review-export')]
    options = dict(workspace='workspace-write', web='disabled')
    with mac_input_view.task_view(facts, code_mounts=mounts, options=options) as (plan, targets):
        assert plan.history is None and (work / relative).samefile(export)
    mac_input_view.retire(root, work)
    with mac_input_view.task_view(review_inputs, code_mounts=[], options=dict(options, workspace='read-only')):
        assert not (work / 'inputs/review').exists()
    mac_input_view.retire(root, work)


def test_review_only_publishes_selected_inputs(review_inputs):
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts = review_inputs
    root, work, job = facts['root'], facts['work'], facts['job']
    options = dict(workspace='workspace-write', web='disabled')
    altered = dict(facts, job=dict(job, delivery_sources={'catalogue': True}))
    (work/'inputs').mkdir(exist_ok=True)
    (work/'inputs/delivery-candidates.json').write_text('[]')
    with pytest.raises(UnsupportedExecution, match='selected inputs'):
        with mac_input_view.task_view(altered, code_mounts=[], options=options):
            pytest.fail('Unexpected delivery catalogue')
    assert not mac_input_view.registered(root, work)
    (work/'inputs/delivery-candidates.json').unlink()
    for _ in range(2):
        with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
            assert plan.history is None
            assert len(targets) == 2
            assert (work/job['direct_materials'][0]['path']).read_text() == 'selected claim'
            assert not (work/'inputs/history').exists()
            assert not (work/'inputs/parents/003').exists()
            assert not list((work/'inputs').rglob('other.txt'))
        mac_input_view.retire(root, work)
        c._validate_inputs(root, work, job)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires native macOS Seatbelt')
def test_installed_codex_review_sandbox(review_inputs, tmp_path):
    import shutil
    import subprocess
    from pathlib import Path
    from scidiscovery.research_loop import mac_codex

    program = shutil.which('codex')
    if not program:
        pytest.skip('Local Codex CLI unavailable')
    binary = Path(program).resolve(strict=True)
    facts = review_inputs
    root, work = facts['root'], facts['work']
    subject = facts['job']['direct_materials'][0]['path']
    sibling = facts['material_paths'][subject].with_name('other.txt')
    requester = c.host_record(c.workspace(root, 3))/'science-output.json'
    assert sibling.read_text() == 'unselected' and 'requester opinion' in requester.read_text()
    home = tmp_path/'home'
    home.mkdir()
    flags = mac_codex.prepare(facts, code_mounts=[], executable=binary,
                              options=dict(workspace='workspace-write', web='disabled', network=False))
    script = r'''
set -eu
grep -q 'selected claim' "$1"
grep -q 'Review one exact' inputs/global/objective.md
for path in "$2" "$3"; do
    if msg=$(cat "$path" 2>&1); then exit 1; fi
    echo "$msg" | grep -Eq 'Operation not permitted|Permission denied'
done
echo reviewed > artifacts/report
'''
    try:
        subprocess.run([Path(program).absolute(), *flags, 'sandbox', '-P', mac_codex.PROFILE, '-C', work, '--',
                        '/bin/sh', '-c', script, 'probe', subject, sibling, requester],
                       cwd=work, env=_installed_codex_env(home), check=True, timeout=20)
        assert (work/'artifacts/report').read_text() == 'reviewed\n'
    finally:
        mac_input_view.retire(root, work)


@pytest.fixture
def skill_inputs(tmp_path, monkeypatch):
    from scidiscovery.research_loop import controller, skill_supply
    from test_pi_resources import selected_library
    library = selected_library(tmp_path)
    monkeypatch.setattr(skill_supply, 'source_root', lambda: library)
    public = tmp_path/'public'
    public.mkdir()
    objective = public/'objective.md'
    objective.write_text('Check one selected skill.')
    root = tmp_path/'instance'
    controller.prepare(root, objective, public, ['codex'], max_tokens=1000, max_seconds=60,
        max_steps=3, model='fake', reasoning_effort='low', search_policy=None,
        experiment_mode='external', skills=dict(sets=dict(selected=dict(items=['alpha']))),
        role_profiles={'W': dict(skill_set='selected')})
    job = c.build_job(root, 1, 'W', [])
    return views.load_source_facts(root, job, c.workspace(root, 1), policy=c.settings(root)), library


def test_codex_skill_scope(skill_inputs, tmp_path, monkeypatch):
    from scidiscovery.research_loop import budget_notice, mac_codex
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, library = skill_inputs
    plan = access_plan.preview(facts, code_mounts=[], workspace='workspace-write')
    options = dict(workspace='workspace-write', sandbox_workspace_write=dict(writable_roots=[library / 'beta']))
    with pytest.raises(UnsupportedExecution, match='protected location'):
        mac_input_view.additional_writes(plan, facts, (library / 'alpha',), options, None)
    home = tmp_path/'home'
    skills = mac_codex._selected_skills(facts, home, None)
    assert [row['path'] for row in skills] == [str(library/'alpha/SKILL.md')]
    other = dict(name='alpha', enabled=True, scope='repo', path=str(library/'beta/SKILL.md'))
    row = dict(cwd=str(facts['work']), errors=[], skills=[other])
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *args, **kw: dict(data=[row]))
    with pytest.raises(UnsupportedExecution, match='discover'):
        mac_codex._check_skills([], facts['work'], {}, skills, 1)
    (library/'alpha/redirect').symlink_to(library/'beta')
    with pytest.raises(UnsupportedExecution, match='symlinks'):
        mac_codex._selected_skills(facts, home, None)


def test_codex_exposes_only_the_selected_skill_projection(skill_inputs, tmp_path):
    from scidiscovery.research_loop import mac_codex, native_app_server
    facts, library = skill_inputs
    work, home = facts['work'], tmp_path/'home'
    skills = mac_codex._selected_skills(facts, home, None)
    (work/'.agents/private').touch()
    with pytest.raises(mac_codex.UnsupportedExecution, match='sibling'):
        mac_codex._selected_skills(facts, home, None)
    (work/'.agents/private').unlink()
    flags = mac_codex.prepare(facts, skills=skills, code_mounts=[], executable=Path(sys.executable).resolve(),
        options=dict(workspace='workspace-write', network=False, web='disabled'))
    config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
    rules = config['permissions'][mac_codex.PROFILE]['filesystem']
    assert str(work/'.agents') not in rules
    assert rules[str(work)] == rules[str(library/'alpha')] == 'read'
    assert str(library) not in rules and str(library/'beta') not in rules


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires installed macOS Codex')
def test_installed_codex_skill_inventory(skill_inputs, tmp_path):
    import shutil
    import subprocess
    from scidiscovery.research_loop import backends, mac_codex
    from scidiscovery.research_loop.storage_policy import Deadline
    if not shutil.which('codex'):
        pytest.skip('Local Codex CLI unavailable')
    facts, library = skill_inputs
    work = facts['work']
    home = tmp_path/'home'
    home.mkdir()
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=backends._native_options({})), schema_transport='prompt')
    backend.stage_notice(work)
    args = backend.launch(dict(model='fixture'), work, tmp_path/'pending', None, 'test')
    context = Deadline(30)
    launch = mac_codex.launch_facts(backend, facts, home=home, args=args, code_mounts=[], context=context)
    try:
        assert str(library/'alpha') in launch['flags'][1] and str(library/'beta') not in launch['flags'][1]
        env = _installed_codex_env(home)
        # Codex recursively discovers nested manuals. This fixture includes
        # one that would introduce an unselected instruction.
        with pytest.raises(mac_codex.UnsupportedExecution, match='discover'):
            backend.prepare_launch(args, work, 0, env, launch, context)
        (library/'alpha/scripts/SKILL.md').unlink()
        backend.prepare_launch(args, work, 0, env, launch, context)
        script = '''
grep -q 'Manual version one' .agents/skills/alpha/SKILL.md || exit 1
grep -q 'live resource' .agents/skills/alpha/scripts/run.py || exit 1
if message=$(cat "$1" 2>&1); then exit 1; fi
case "$message" in *"Operation not permitted"*|*"Permission denied"*) exit 0;; *) exit 1;; esac
'''
        subprocess.run([launch['binary'], *launch['flags'], 'sandbox', '-P', mac_codex.PROFILE,
            '-C', work, '--', '/bin/sh', '-c', script, 'probe', library/'beta/SKILL.md'],
            cwd=work, env=env, timeout=20, check=True)
    finally:
        launch['release_view'](facts['root'], work)


@pytest.mark.parametrize('final_only', [False, True])
def test_closeout_assessment_uses_frozen_catalogue(tmp_path, final_only):
    from scidiscovery.research_loop import budget, controller, delivery, execution
    from test_delivery import delivery_policy

    public = tmp_path/'public'
    public.mkdir()
    objective = public/'objective.md'
    objective.write_text('Select a retained candidate.')
    script = tmp_path/'adapter.py'
    script.write_text('raise AssertionError("No delivery during view preparation")')
    adapter = dict(adapter=str(script), launcher_argv=[sys.executable, str(script)],
                   config={}, target={}, inputs=[], source_roots=[str(public)], readonly_inputs_version=1)
    scene = tmp_path/'instance'
    controller.prepare(scene, objective, public, ['fake'], max_tokens=10000, max_seconds=600,
                       max_steps=6, model='fake', reasoning_effort='high', search_policy=None,
                       node_budget_policy={role: dict(max_observed_tokens=1000, max_seconds=30) for role in "HWAE"},
                       delivery_policy=delivery_policy(adapter))

    finish(scene, 1, 'H', [], action='wait')
    nodes = [dict(step=1, seal_ref=c.record_ref(execution.origin(scene, 1) / 'result-identity.json'))]
    sources = delivery.catalogue_sources(scene, nodes)
    budget.begin_closeout(scene, 1, 2, 'assessment fixture', final_only=final_only, delivery_sources=sources)
    job = c.build_job(scene, 2, 'A', [1], purpose='closeout', source_cutoff=1, delivery_sources=sources)
    work = c.workspace(scene, 2)
    facts = views.load_source_facts(scene, job, work)
    catalogue = work/'inputs/delivery-candidates.json'
    original = catalogue.read_bytes()
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write', web='disabled')) as (plan, targets):
        assert catalogue.read_bytes() == original and work/'inputs' in plan.protected
        assert work/'code' not in plan.write_slots
        assert (work/'inputs/parents/001/conclusion.json').is_file()
        assert not any(scene.is_relative_to(path) for path in targets)
    mac_input_view.retire(scene, work)
    c._validate_inputs(scene, work, job)
    from scidiscovery.research_loop import fork_runtime, fork_service
    with controller._writer(scene):
        pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=60, max_steps=4)
    preview = fork_service.preview(scene, 2, child, budget=limits)
    fork_service.create(scene, 2, child, budget=limits, expected_preview_id=preview['preview_id'],
                        operation_id='closeout-catalogue')
    fork_runtime.ensure_phase(child, fork_runtime.bootstrap(child))
    fork_job = fork_runtime.build_selected_job(child, 2)
    fork_work = c.workspace(child, 2)
    published = fork_work / 'inputs/delivery-candidates.json'
    assert published.read_bytes() == original
    fork_facts = views.load_source_facts(child, fork_job, fork_work)
    assert any(entry.source == published and entry.kind == 'catalogue'
               for entry in views.input_plan_from_facts(fork_facts, code_mounts=[]))
    assert fork_runtime.build_selected_job(child, 2) == fork_job
    published.chmod(0o600)
    c.write(published, {})
    with pytest.raises(ValueError, match='catalogue changed'):
        fork_runtime.validate_selected_job(child, fork_work, fork_job)


@pytest.mark.parametrize('role,intent', [('H','revise_h'), ('A','review'), ('E','extract')])
def test_consultation_inputs(scene, role, intent):
    finish(scene, 1, 'W', [], stage_intent=intent)
    job = c.build_job(scene, 2, role, [1], evidence_return={'role':'W','step':1})
    work = c.workspace(scene, 2)
    facts = views.load_source_facts(scene, job, work)
    assert job['purpose'] == 'worker_consultation'
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write', web='disabled')):
        assert (work / 'inputs/parents/001/conclusion.json').is_file()
    mac_input_view.retire(scene, work)


def test_terminal_report_view(tmp_path):
    from test_final_a_completion_contract import prepare, final_job
    root = prepare(tmp_path)
    job = final_job(root)
    work = c.workspace(root, job['step'])
    facts = views.load_source_facts(root, job, work)
    assert job['final_only'] and job['final_report']
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write', web='disabled')):
        assert (work / 'inputs/global/objective.md').is_file()
    mac_input_view.retire(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin registered wake outputs')
@pytest.mark.parametrize('local,execute', [(True, False), (False, False),
    pytest.param(True, True, marks=pytest.mark.process_e2e, id='sandbox')])
def test_wake_output_keeps_accepted_owner_through_bridge_and_recovery(worker, local, execute, monkeypatch):
    import subprocess
    from test_mount_fact_consumers import _reads
    from scidiscovery.research_loop import (accepted_budget, execution, experiment_client, experiments, mac_command,
                                            originals, worker_execution_bridge as bridge)
    facts, _ = worker
    root, work, job = facts['root'], facts['work'], facts['job']
    record = execution.origin(root, 2)
    scope = dict(step=2, role='W', job_ref=c.record_ref(root / 'jobs/002.json'))
    config = dict(scope=scope, worker_view_version=1, run_argv=[sys.executable, '-I'],
                  execution_interface=dict(executor='local_execution:command'),
                  record_dir=str(experiment_client.record_directory(root, 2)))
    call = 'wake-call'
    base = views.dynamic_root(root, work, 'retained-experiments') if local else root / 'host-runtime'
    output = base / call / 'outputs/nested/answer'
    output.parent.mkdir(parents=True)
    output.write_bytes(b'42')
    accepted = root / 'host-runtime/wake-fixture/accepted.json'
    observed = accepted.with_name('observation.json')
    c.write(record / 'experiment-config.json', config)
    c.write(accepted, dict(call_id=call, scope=scope, interface=config['execution_interface']))
    descriptor = dict(name='nested/answer', local_path=str(output), size_bytes=2, media_type='text/plain')
    reference = experiments.proof(output)
    c.write(observed, dict(accepted=c.file_ref(accepted), scientific_outputs=[dict(reference, descriptor=descriptor)]))
    intent = dict(task_ref=scope['job_ref'])
    c.write(record / 'native-intent.json', intent)
    accepted_budget.accept_native(root, 2, record, intent)
    accepted_budget.accept_terminal(root, 2, record, meter=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0),
        unknown=False, metering=dict(coverage='terminal', reporting_delay_unmeasured=False, inflight_usage_unknown=False))
    resumed = record / 'continuations/001'
    first = c.record_ref(record / 'native-intent.json')
    continuation = dict(attempt=1, task_ref=scope['job_ref'], root_intent_ref=first,
        previous={'native-intent.json': first}, execution_wake=dict(observations=[c.file_ref(observed)]))
    c.write(resumed / 'native-intent.json', continuation)
    accepted_budget.accept_native(root, 2, resumed, continuation)
    facts = views.load_source_facts(root, job, work)
    logical = work / 'work/execution-results' / call / 'outputs/nested/answer'
    alias = dict(path=logical.relative_to(root).as_posix(), size_bytes=2)
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')) as (plan, _):
        assert logical.samefile(output) and work / 'work/retained-experiments' in plan.live_readonly
        tracked = {record / 'native-intent.json', resumed / 'native-intent.json', accepted, observed,
                   record / 'experiment-config.json'}
        with monkeypatch.context() as patch:
            counts = _reads(patch, tracked)
            ordinary = work / 'inputs/global/objective.md'
            assert experiment_client.input_reference(config, ordinary)['size_bytes'] > 0
            assert not counts
            client = experiment_client.load_input_facts(config, logical)
            assert experiment_client._observe_input_reference(config, logical, facts=client) == reference
            assert experiment_client._observe_payload_path(config, logical, facts=client) == output
        assert counts == {path: 1 for path in tracked}
        assert experiment_client.code_selection(config, logical) is None
        assert originals.resolve_root_ref(root, alias) == output
        assert bridge._arguments(['run', '--payload', str(logical.relative_to(work))], work, config) == [
            'run', '--payload', str(logical)]
        with pytest.raises(experiments.CallerError):
            bridge._arguments(['run', '--output', str(logical)], work, config)
        with pytest.raises(experiments.CallerError):
            bridge._arguments(['describe', '--output', str(logical.with_name('new'))], work, config)
        directory = experiments.Records(config).root / 'calls/follow-up'
        directory.mkdir(parents=True)
        snapshot = directory / 'source.py'
        command = [*config['run_argv'], str(snapshot)]
        followup = dict(command=command, script_index=2, source_script=str(logical), script=reference,
                        call_id='follow-up', interface=config['execution_interface'], cwd=str(work))
        argv, cwd, finish_call = mac_command.local_python(config, followup, command, str(work))
        try:
            assert not snapshot.exists() and argv[-1] == str(logical)
            if execute:
                subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, timeout=10, check=True)
        finally:
            finish_call(0, True, True)
    saved = logical.with_name('saved')
    logical.rename(saved)
    logical.write_bytes(b'42')
    with pytest.raises(experiments.IntegrityError):
        experiment_client.input_reference(config, logical)
    with pytest.raises(ValueError):
        originals.resolve_root_ref(root, alias)
    logical.unlink()
    saved.rename(logical)
    mac_input_view.retire(root, work)
    assert not logical.is_symlink() and output.read_bytes() == b'42'
    assert originals.resolve_root_ref(root, alias) == output


def test_wake_outputs_share_registration_and_retire_without_removing_results(worker):
    from pathlib import Path
    facts, _ = worker
    root, work = facts['root'], facts['work']
    output = root / 'retained-result'
    output.write_bytes(b'42')
    logical = Path('work/execution-results/0001-call/outputs/answer')
    facts['wake'] = [(output, logical)]
    options = dict(workspace='workspace-write', web='disabled')
    for _ in range(2):
        with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
            assert (work / logical).samefile(output) and output in targets
            assert work / 'work/execution-results' in plan.live_readonly
            result = work / logical.parents[1] / 'result.json'
            result.write_text('{}')
    mac_input_view.retire(root, work)
    assert not (work / logical).is_symlink() and result.is_file() and output.read_bytes() == b'42'


@pytest.mark.parametrize('in_place,wake_script', [(False, False), (True, False), (True, True), (True, 'same_attempt')])
def test_author_permit_keeps_retained_originals_read_only(worker, monkeypatch, in_place, wake_script):
    from pathlib import Path
    from scidiscovery.research_loop import author_closeout, experiments, mac_codex, native_app_server

    facts, _ = worker
    root, job, work = facts['root'], facts['job'], facts['work']
    record = root / 'native-evidence/002'
    call = '0001-call'
    directory = record / 'calls' / call
    directory.mkdir(parents=True)
    retained = views.dynamic_root(root, work, 'retained-experiments')
    source = (retained / 'earlier/outputs/nested/source.py' if wake_script else directory / 'source.py')
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text('pass')
    if wake_script is True:
        facts['wake'] = [(source, Path('work/execution-results/earlier/outputs/nested/source.py'))]
    logical = retained / call / 'outputs/answer'
    output = logical if in_place else directory / 'answer'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b'42')
    c.write(record / 'experiment-config.json', dict(execution_interface=dict(result_protocol=experiments.LOCAL_RESULT_PROTOCOL)))
    c.write(directory / 'accepted.json', dict(script=experiments.proof(source)))
    c.write(directory / 'completed.json', dict(status='known_success'))
    descriptor = dict(name='answer', local_path=str(output), size_bytes=2, media_type='text/plain')
    c.write(directory / 'execution-observation.json', dict(scientific_outputs=[
        dict(experiments.proof(output), name='answer', descriptor=descriptor)]))
    row = dict(call_id=call, candidate_id=None, status='known_success', originals=str(directory),
               mechanism=None, qualification='fixture')
    calls = [row]
    if wake_script == 'same_attempt':
        assert not facts['wake']
        earlier = directory.parent / 'earlier'
        earlier.mkdir()
        script = earlier / 'generate.py'
        script.write_text('pass')
        c.write(earlier / 'accepted.json', dict(script=experiments.proof(script)))
        c.write(earlier / 'completed.json', dict(status='known_success'))
        descriptor = dict(name='nested/source.py', local_path=str(source), size_bytes=4, media_type='text/plain')
        c.write(earlier / 'execution-observation.json', dict(scientific_outputs=[
            dict(experiments.proof(source), name=descriptor['name'], descriptor=descriptor)]))
        calls.append(dict(row, call_id='earlier', originals=str(earlier)))
    def terminal(root, step, *, with_records):
        assert with_records
        originals = {row['call_id']: tuple(c.read(Path(row['originals']) / name) for name in
            ('accepted.json', 'completed.json', 'execution-observation.json')) for row in calls}
        return dict(facts=dict(scope='fixture', calls=calls), originals=originals,
            config=c.read(record / 'experiment-config.json'))
    monkeypatch.setattr(author_closeout, 'terminal_facts', terminal)
    proof = author_closeout.science_context(root, job, record, permit=dict(step=2))
    facts['author'] = author_closeout.load_science_context_facts(root, job, proof)
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(sys.executable).resolve(),
                              options=dict(workspace='workspace-write', web='disabled', network=False))
    try:
        config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
        rules = config['permissions'][config['default_permissions']]['filesystem']
        assert rules[str(retained)] == 'read' and rules[str(work / 'work')] == 'write'
        assert (retained / call / 'source.py').samefile(source)
        assert logical.samefile(output) and logical.is_symlink() is not in_place
    finally:
        mac_input_view.retire(root, work)
    assert not (retained / call / 'source.py').is_symlink()
    assert not logical.is_symlink() and output.read_bytes() == b'42' and source.read_text() == 'pass'


def test_author_retained_code_export_does_not_admit_other_writable_sources(worker):
    from scidiscovery.research_loop import author_closeout, experiments
    facts, _ = worker
    root, work = facts['root'], facts['work']
    proof = author_closeout.science_context(root, facts['job'], root / 'native-evidence/002')
    facts['author'] = author_closeout.load_science_context_facts(root, facts['job'], proof)
    directory = facts['author']['directory']
    call = '0001-call'
    relative = 'work/retained-experiments/' + call + '/code'
    display = dict(path=(directory / relative).relative_to(root).as_posix())
    row = dict(item=dict(kind='source', code_version=dict(selection='directory'), display=display),
               code_identity=(2, call))
    facts['author']['entries'].append(row)
    export = root / 'export'
    export.mkdir()
    mounts = [(export, work / relative, 2, call)]
    with mac_input_view.task_view(facts, code_mounts=mounts, options=dict(workspace='workspace-write')) as (_, targets):
        assert export in targets and (work / relative).samefile(export)
    mac_input_view.retire(root, work)
    assert export.is_dir() and not (work / relative).is_symlink()
    for source, destination in [('work/draft', 'work/draft'),
                                ('work/retained-experiments/a/outputs/x', 'work/retained-experiments/b/x'),
                                ('work/retained-experiments/a/outputs/x', 'work/retained-experiments/b/outputs/x')]:
        display = dict(path=(directory / destination).relative_to(root).as_posix())
        facts['author']['entries'] = [dict(item=dict(kind='source', display=display), source=work / source)]
        with pytest.raises(experiments.UnsupportedExecution, match='overlaps'):
            access_plan.preview(facts, code_mounts=[], workspace='workspace-write')


def test_author_uses_only_projected_inputs_without_overwriting_task(worker):
    from pathlib import Path
    from scidiscovery.research_loop import author_closeout, mac_codex, native_app_server
    facts, _ = worker
    root, job, work = facts['root'], facts['job'], facts['work']
    task = (work / 'science-task.json').read_bytes()
    proof = author_closeout.science_context(root, job, root / 'native-evidence/002')
    author = author_closeout.load_science_context_facts(root, job, proof)
    facts['author'] = author
    flags = mac_codex.prepare(facts, code_mounts=[], executable=Path(sys.executable).resolve(),
                              options=dict(workspace='workspace-write', web='disabled', network=False))
    config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
    rules = config['permissions'][config['default_permissions']]['filesystem']
    assert rules[str(work / 'science-task.json')] == 'deny'
    assert (work / access_plan.AUTHOR_TASK).samefile(author['directory'] / 'science-task.json')
    parent = 'inputs/parents/001/conclusion.json'
    assert (work / parent).samefile(author['directory'] / parent)
    if sys.platform == 'darwin':
        c._validate_inputs(root, work, job)
        assert author_closeout.validate_science_context(root, job, proof) == author['directory']
        intent = dict(task_ref=c.record_ref(root / 'jobs/002.json'), author_context_version=1,
                      author_closeout_science_context=proof)
        restored = views.load_source_facts(root, job, work, native=dict(record=c.host_record(work), intent=intent),
                                           author_facts=author)
        assert restored['author'] is author
    mac_input_view.retire(root, work)
    assert (work / 'science-task.json').read_bytes() == task


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author input registration')
def test_author_entry_reads_one_registration_and_checks_terminal_facts(worker, monkeypatch):
    from scidiscovery.research_loop import author_closeout
    from test_mount_fact_consumers import _reads
    facts, _ = worker
    root, job, work = facts['root'], facts['job'], facts['work']
    record = c.host_record(work)
    proof = author_closeout.science_context(root, job, record)
    facts['author'] = author_closeout.load_science_context_facts(root, job, proof)
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
    mac_input_view.prepare(facts, plan)
    config = record / 'experiment-config.json'
    c.write(config, {})
    c.write(record / 'continuations/001/experiment-config.json', {})
    permit = dict(scope='author_closeout_only', original_experiment_config=author_closeout._ref(root, config))
    intent = dict(attempt=1, author_context_version=1, author_closeout_science_context=proof)
    observed = []
    monkeypatch.setattr(author_closeout, '_verify_intent', lambda *args: (None, permit, permit))
    monkeypatch.setattr(author_closeout, '_require_original_facts', lambda *args: observed.append('original'))
    def terminal(*args, with_records):
        assert with_records
        observed.append('terminal')
        return dict(config_bytes=config.read_bytes())
    monkeypatch.setattr(author_closeout, 'terminal_facts', terminal)
    manifest = views._binding(root, work).parent / 'mac-inputs/bindings.json'
    counts = _reads(monkeypatch, {manifest})
    accepted, context = author_closeout.load_intent_eligibility(root, job, intent)
    assert accepted == permit and context['directory'] == facts['author']['directory']
    assert counts == {manifest: 1} and observed == ['original', 'terminal']
    mac_input_view.retire(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author input registration')
def test_author_rebuilds_incomplete_view_without_opening_it_to_execution(worker, monkeypatch):
    from scidiscovery.research_loop import atomic_files, author_closeout, code_versions, native
    facts, _ = worker
    root, job, work = facts['root'], facts['job'], facts['work']
    proof = author_closeout.science_context(root, job, c.host_record(work))
    facts['author'] = author_closeout.load_science_context_facts(root, job, proof)
    call = '0001-call'
    export = root / 'code-export'
    export.mkdir()
    relative = 'work/retained-experiments/' + call + '/code'
    display = dict(path=(facts['author']['directory'] / relative).relative_to(root).as_posix())
    row = dict(item=dict(kind='source', code_version=dict(selection='directory'), display=display),
               code_identity=(2, call))
    facts['author']['entries'].append(row)
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[(export, work / relative, 2, call)])
    monkeypatch.setattr(code_versions, 'cleanup_export', lambda *a, **kw: export.rmdir())

    def cleanup():
        native._cleanup_code_exports(root, [(2, call)], launch_started=False, process=None,
                                     cleanup=None, bridge_stopped=True, work=work)

    with monkeypatch.context() as patch:
        move = atomic_files.rename_exclusive
        def interrupt(stage, destination):
            if stage.is_symlink() and destination.is_relative_to(work):
                raise InterruptedError()
            move(stage, destination)
        patch.setattr(atomic_files, 'rename_exclusive', interrupt)
        with pytest.raises(InterruptedError):
            mac_input_view.prepare(facts, plan)
    for stage in ('publish', 'retire'):
        cleanup()
        assert export.is_dir()
        with pytest.raises(ValueError, match='Inactive'):
            c._validate_inputs(root, work, job)
        with pytest.raises(ValueError, match='Inactive'):
            mac_input_view.registered_sources(root, work)
        facts['author'] = author_closeout.load_science_context_facts(root, job, proof)
        facts['author']['entries'].append(row)
        mac_input_view.prepare(facts, plan)
        c._validate_inputs(root, work, job)
        if stage == 'publish':
            store = views._binding(root, work).parent / 'mac-inputs'
            (store / 'retiring').touch()
            (work / access_plan.AUTHOR_TASK).unlink()
    mac_input_view.retire(root, work)
    cleanup()
    assert not export.exists()


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author compiler display')
def test_active_author_original_uses_the_loaded_compiler_seal(review_inputs, monkeypatch):
    from scidiscovery.research_loop import handoff_state, originals
    root, work, job = review_inputs['root'], review_inputs['work'], review_inputs['job']
    material = job['direct_materials'][0]
    original = review_inputs['material_paths'][material['path']]
    display, export = root / 'author/science-task.json', root / 'author/compiled.py'
    c.write(display, {})
    export.write_text('pass')
    path = work / material['path']
    mac_input_view.prepare_links(root, work, [
        views.InputBinding(work / access_plan.AUTHOR_TASK, display, 'author_task'),
        views.InputBinding(path, export, 'code')], compiler_entries=[dict(material=material, compiler=dict(path='compiler.json'))])
    ref = dict(path=str(path), size_bytes=material['size_bytes'])
    with pytest.raises(ValueError, match='accepted original'):
        originals.resolve_root_ref(root, ref)
    load = handoff_state.load_material_sources
    calls = []
    def compiled(*args, **kwargs):
        producers = load(*args, **kwargs)
        producer = producers[int(Path(material['path']).parts[2])]
        calls.append(producer)
        producer['seal'] = dict(producer['seal'], compiled_implementations=[dict(material=material, compiler=dict(path='compiler.json'))])
        return producers
    monkeypatch.setattr(handoff_state, 'load_material_sources', compiled)
    assert originals.resolve_root_ref(root, ref) == original
    assert len(calls) == 1
    mac_input_view.retire(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author input registration')
def test_active_author_original_preserves_history_and_private_omissions(worker, monkeypatch):
    from scidiscovery.research_loop import originals
    facts, plan = worker
    root, work, job = facts['root'], facts['work'], facts['job']
    context = root / 'author'
    c.write(context / 'science-task.json', {})
    page = 'inputs/history/experiments/001.json'
    private = 'inputs/recovered/001/call/originals/accepted.json'
    rows = []
    for name in (page, private):
        original = root / 'retained' / name
        c.write(original, dict(private=True))
        rows.append(dict(path=name, source=str(original), size_bytes=original.stat().st_size))
    c.write(context / page, dict(experiments=[]))
    history = dict(job['history'], inputs=rows[:1], execution_recovery_materials=rows[1:])
    monkeypatch.setattr(c, 'read_accepted_job', lambda *args, **kwargs: dict(job, history=history))
    mac_input_view.prepare_links(root, work, [
        *plan.inputs,
        views.InputBinding(work / access_plan.AUTHOR_TASK, context / 'science-task.json', 'author_task'),
        views.InputBinding(work / page, context / page, 'author')])
    for row in rows:
        assert originals.resolve_root_ref(root, dict(path=str(work / row['path']))) == Path(row['source'])
    assert not (work / private).exists()
    (root / 'retained' / private).unlink()
    with pytest.raises(FileNotFoundError):
        originals.resolve_root_ref(root, dict(path=str(work / private)))
    mac_input_view.retire(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Author compiler display')
def test_author_display_accepts_only_sealed_compiler_slots(tmp_path):
    work = tmp_path / 'node'
    work.mkdir()
    material = dict(path='inputs/parents/001/artifacts/client.json')
    original = tmp_path / 'client.json'
    original.write_text('client')
    export = tmp_path / 'compiled.py'
    export.write_text('source')
    task = tmp_path / 'science-task.json'
    task.write_text('{}')
    path = work / material['path']
    mac_input_view.prepare_links(tmp_path, work, [
        views.InputBinding(work / access_plan.AUTHOR_TASK, task, 'author_task'),
        views.InputBinding(path, export, 'code')], compiler_entries=[dict(material=material, compiler=dict(path='compiler.json'))])
    verify = mac_input_view.input_display_check(tmp_path, work, preparing_author=True)
    with pytest.raises(ValueError, match='accepted original'):
        verify(material, original, sources={1: dict(seal={})})
    sources = {1: dict(seal=dict(compiled_implementations=[dict(material=material, compiler=dict(path='compiler.json'))]))}
    verify(material, original, sources=sources)
    with pytest.raises(ValueError, match='sealed compiler'):
        verify(material, original, sources={1: dict(seal=dict(compiled_implementations=[
            dict(material=material, compiler=dict(path='other.json'))]))})
    with pytest.raises(ValueError, match='accepted original'):
        verify(material, original, sources={1: dict(owner=None)})
    path.unlink()
    path.symlink_to(export)
    with pytest.raises(ValueError, match='link changed'):
        verify(material, original, sources=sources)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin custom exec transport')
@pytest.mark.parametrize('managed,resume,execute', [
    (False, False, False), (True, False, False), (False, True, False), (True, True, False),
    pytest.param(True, True, True, marks=pytest.mark.process_e2e, id='sandbox')])
def test_custom_launcher_accepts_generated_exec_and_resume_only_for_own_result(worker, tmp_path, managed, resume, execute):
    import subprocess
    from scidiscovery.research_loop import backends, execution
    from scidiscovery.research_loop.experiments import UnsupportedExecution

    facts, _ = worker
    work, root = facts['work'], facts['root']
    origin = execution.origin(root, 2)
    record = origin / 'continuations/001' if resume else origin
    record.mkdir(parents=True, exist_ok=True)
    pending = record / 'result.pending.json'
    script = tmp_path / 'custom launcher.py'
    script.write_text('''from pathlib import Path
import sys
pending = Path(sys.argv[sys.argv.index('--output-last-message') + 1])
try:
    (pending.parents[2] / pending.name).write_text('wrong attempt')
except PermissionError:
    pass
else:
    raise AssertionError('earlier attempt was writable')
pending.write_text('current attempt')
''')
    backend = backends.Codex(dict(native_launcher_argv=[sys.executable, '-I', '-B', str(script)],
        native_options=dict(workspace='workspace-write', network=False, web='disabled')))
    profile = dict(model='fixture', reasoning_effort='high')
    args = backend.launch(profile, work, pending, None, 'data containing --output-last-message')
    facts['native']['record'] = record
    if managed:
        launcher = views.prepare_experiment_launcher(work, [sys.executable, '-m',
            'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
            str(work / 'work/experiment'), '--same-turn-wait', '--'])
        facts = dict(facts, job=dict(facts['job'], experiment_mode='local'),
            policy=dict(experiment_mode='local', execution_config=dict(executor='local_execution:command',
                configuration=dict(run_argv=[sys.executable, '-I']))),
            native=dict(facts['native'], experiment_launcher=launcher))
        args = backend.experiment_tool_path(args, str(launcher.parent) + ':/usr/bin')
    if resume:
        args, _ = backend.resume(args, profile, work, pending, None, dict(thread_id='thread-1'))

    def prepare(argv):
        return backend.load_launch_facts(root, facts['job'], work, home=tmp_path, args=argv,
            context=None, selected_code=[], source_facts=facts, policy=facts['policy'])

    other = str(origin / pending.name if resume else record / 'another-attempt.json')
    changed = list(args)
    changed[changed.index('--output-last-message') + 1] = other
    invalid_prefix = list(args)
    invalid_prefix[len(backend.launcher) + 1] = '--'
    for bad in (changed, invalid_prefix, [*args[:-1], '--output-last-message', other, '-'],
                [*args[:-1], '--output-last-message=' + other, '-'], [*args[:-1], '-o', other, '-']):
        with pytest.raises(UnsupportedExecution, match='result must belong'):
            prepare(bad)
        assert not mac_input_view.registered(root, work)
    original = list(args)
    info = prepare(args)
    try:
        command = backend.wrap_launch(args, info)
        assert command == [*info['prefix'], *original]
        assert args == original and info['enforcement'] == 'mac_command'
        assert any(arg.endswith('=' + str(pending)) for arg in info['prefix'])
        if execute:
            subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, timeout=10, check=True)
            assert pending.read_text() == 'current attempt'
            assert not (origin / pending.name).exists()
    finally:
        info['release_view'](root, work)


def test_custom_launcher_pins_output_and_treats_paths_as_data(worker, tmp_path):
    from types import SimpleNamespace
    from scidiscovery.research_loop import mac_command, execution
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, _ = worker
    record = execution.origin(facts['root'], 2)
    facts['native']['record'] = record
    script = tmp_path / 'a"(unsafe).py'
    script.touch()
    launcher = [sys.executable, str(script)]
    backend = SimpleNamespace(standard=False, launcher=launcher,
                              options=dict(workspace='workspace-write', web='disabled', network=False))
    args = [*launcher, 'exec', '--json', '--output-last-message', str(record / 'other')]
    with pytest.raises(UnsupportedExecution, match='result must belong'):
        mac_command.launch_facts(backend, facts, args, code_mounts=[], context=None)
    args[-1] = str(record / 'result.pending.json')
    result = mac_command.launch_facts(backend, facts, args, code_mounts=[], context=None)
    prefix = result['prefix']
    assert prefix[0] == '/usr/bin/sandbox-exec' and str(script) not in prefix[-1]
    assert any(arg.endswith('=' + str(script)) for arg in prefix)
    assert any(arg.endswith('=' + args[-1]) for arg in prefix)
    assert not any(arg.endswith('=' + str(record)) and '(subpath (param "' + arg[2:].split('=')[0] + '"))' in prefix[-1]
                   for arg in prefix)
    result['release_view'](facts['root'], facts['work'])


def test_codex_binary_cannot_be_an_additional_writable_alias(worker, tmp_path):
    from scidiscovery.research_loop import mac_codex
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, _ = worker
    extra = tmp_path / 'bin'
    extra.mkdir()
    binary = extra / 'codex'
    binary.touch(mode=0o700)
    (facts['work'] / 'artifacts/alias').hardlink_to(binary)
    options = dict(workspace='workspace-write', network=False,
                   sandbox_workspace_write=dict(writable_roots=[str(extra)]))
    with pytest.raises(UnsupportedExecution, match='protected'):
        mac_codex.prepare(facts, code_mounts=[], executable=binary, options=options)


def test_writable_alias_across_workspace_and_additional_root(worker, tmp_path):
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, _ = worker
    extra = tmp_path / 'extra'
    extra.mkdir()
    draft = facts['work'] / 'artifacts/draft'
    draft.touch()
    (extra / 'second').hardlink_to(draft)
    options = dict(workspace='workspace-write', sandbox_workspace_write=dict(writable_roots=[str(extra)]))
    with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
        assert extra in plan.write_slots and draft.parent in plan.write_slots
        assert extra not in targets
    with pytest.raises(UnsupportedExecution, match='protected'):
        with mac_input_view.task_view(facts, code_mounts=[], options=options, runtime_targets=(extra,)):
            pytest.fail('Granted a protected runtime root')
    (tmp_path / 'outside').hardlink_to(draft)
    with pytest.raises(UnsupportedExecution, match='hard link'):
        with mac_input_view.task_view(facts, code_mounts=[], options=options):
            pytest.fail('Granted a writable alias of an external file')


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS host path comparison')
def test_additional_write_rejects_project_name_alias(worker, tmp_path):
    from scidiscovery.research_loop import experiments
    facts, plan = worker
    base = tmp_path / 'Café'
    base.mkdir()
    alias = tmp_path / 'CAFE\u0301'
    if not alias.exists():
        alias.mkdir()  # A case-sensitive volume still needs portable declarations.
    facts['job'] = dict(facts['job'], project=dict(base_root=str(base)))
    options = dict(workspace='workspace-write', sandbox_workspace_write=dict(writable_roots=[str(alias)]))
    with pytest.raises(experiments.UnsupportedExecution, match='protected'):
        mac_input_view.additional_writes(plan, facts, (), options, None)


@pytest.mark.parametrize('location', ['git', 'editable', 'public', 'home', 'default-codex', 'active-codex', 'frozen-login', 'gate', 'venv'])
def test_additional_write_protects_canonical_controls(worker, tmp_path, monkeypatch, location):
    from scidiscovery.research_loop import experiments
    facts, plan = worker
    home = tmp_path / 'real-home'
    base = tmp_path / 'project'
    public = tmp_path / 'real-public'
    actual = tmp_path / 'active-home'
    for path in (home / '.codex', base / '.git', base / 'src', public, actual):
        path.mkdir(parents=True)
    (tmp_path / 'home-link').symlink_to(home)
    (tmp_path / 'public-link').symlink_to(public)
    monkeypatch.setenv('HOME', str(tmp_path / 'home-link'))
    monkeypatch.setenv('CODEX_HOME', '')
    facts['job'] = dict(facts['job'], project=dict(base_root=str(base)), public_root=str(tmp_path / 'public-link'))
    from scidiscovery.research_loop import instance_owner
    gate = tmp_path / 'gates'
    gate.mkdir()
    monkeypatch.setattr(instance_owner, '_gate_directory', lambda: gate)
    if location == 'venv':
        monkeypatch.setattr(sys, 'prefix', str(actual))
    if location == 'frozen-login':
        facts['policy'] = dict(facts.get('policy', {}), codex_store=dict(login=str(actual)))
    root = {'frozen-login': actual, 'gate': gate, 'git': base / '.git', 'editable': base / 'src', 'public': public,
            'home': home, 'default-codex': home / '.codex', 'active-codex': actual, 'venv': actual}[location]
    options = dict(workspace='workspace-write', sandbox_workspace_write=dict(writable_roots=[str(root)]))
    with pytest.raises(experiments.UnsupportedExecution, match='protected'):
        kwargs = dict(codex_home=actual) if location == 'active-codex' else {}
        mac_input_view.additional_writes(plan, facts, (), options, None, **kwargs)


@pytest.mark.parametrize('reader', ['runner', 'local', 'absent', 'wrong-owner', 'unconfirmed'])
def test_ready_project_view_retires_only_after_its_readers_stop(worker, tmp_path, monkeypatch, reader):
    from scidiscovery.research_loop import experiment_client, host_clock, mac_project, project_layout, runtime

    facts, _ = worker
    root, work = facts['root'], facts['work']
    base = tmp_path / 'base'
    base.mkdir()
    layout = dict(base_root=str(base), editable=['src'], scratch=['nested/build', 'cache'], outputs=[],
                  base_identity=dict(object_format='sha1', commit='a' * 40))
    monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
    facts['job'] = dict(facts['job'], project=layout)
    facts['policy'] = dict(project=layout, execution_config=dict(executor='local_execution:command'))
    (work / 'project/src').mkdir(parents=True)
    options = dict(workspace='workspace-write')
    link = work / 'inputs/project/cache'
    with mac_input_view.task_view(facts, code_mounts=[], options=options):
        (link / 'old').write_text('keep')
    old = link.readlink()
    first = facts['native']['record']
    binding = c.record_ref(root / 'jobs/002.json')
    boot = host_clock.boot_id()
    receipt = dict(pid=999991, pgid=999991, sid=999991, start_ticks=1, ppid=1, boot_id=boot, task_ref=binding)
    c.write(first / 'runner-process.json', receipt)
    if reader != 'unconfirmed':
        c.write(first / 'native-process.json', dict(receipt, task_ref={} if reader == 'wrong-owner' else binding))
    monkeypatch.setattr(runtime, 'process_identity', lambda *a: dict(receipt, state='R' if reader == 'runner' else 'Z'))
    if sys.platform == 'darwin':
        from scidiscovery.research_loop import darwin_process
        monkeypatch.setattr(darwin_process, 'group_absent', lambda pgid: True)
    call = experiment_client._record_directory_from_facts(root, 2, facts['job']) / 'calls/original'
    if reader == 'local':
        c.write(call / 'process.json', dict(receipt, task_ref=dict(path=str(call / 'accepted.json'))))
        monkeypatch.setattr(runtime, 'bound_group_stopped', lambda *a: False)
    current = first / 'continuations/001'
    facts['native'].update(record=current, records=(first, current), intent=dict(attempt=1))
    if reader != 'absent':
        with pytest.raises(ValueError, match='Cannot retire project inputs'):
            with mac_input_view.task_view(facts, code_mounts=[], options=options):
                pytest.fail('A live or unverified reader lost its view')
        assert link.readlink() == old
        assert mac_input_view.active_registration(root, work)
    else:
        with mac_input_view.task_view(facts, code_mounts=[], options=options):
            for slot in layout['scratch']:
                assert (work / 'inputs/project' / slot).samefile(mac_project.scratch_root(work, 1) / slot)
            assert not (link / 'old').exists()
        mac_input_view.retire(root, work)
    assert (old / 'old').read_text() == 'keep'


@pytest.mark.parametrize('role,execute', [
    *((role, False) for role in ('H', 'A', 'E', 'W', 'review')),
    pytest.param('review', True, marks=[pytest.mark.process_e2e,
        pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Seatbelt')], id='sandbox'),
    pytest.param('W', True, marks=[pytest.mark.process_e2e,
        pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Seatbelt')], id='worker-sandbox')])
def test_project_overlay_permissions_and_scratch_follow_attempt(request, tmp_path, monkeypatch, role, execute):
    from scidiscovery.research_loop import mac_codex, mac_project, native_app_server, project_layout
    facts = request.getfixturevalue('review_inputs') if role == 'review' else request.getfixturevalue('worker')[0]
    base = tmp_path / 'base'
    (base / 'src').mkdir(parents=True)
    project = dict(base_root=str(base), editable=['src'], scratch=['build'], outputs=['out'],
                   base_identity=dict(object_format='sha1', commit='a' * 40))
    monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
    facts['job'] = dict(facts['job'], project=project, role='A' if role == 'review' else role)
    facts['policy'] = dict(project=project)
    work = facts['work']
    if role == 'W':
        (work / 'project/src').mkdir(parents=True)
    logical = work / 'inputs/project'
    options = dict(workspace='workspace-write', network=False)
    for attempt in (0, 1):
        facts['native']['intent'] = dict(attempt=attempt)
        with mac_input_view.task_view(facts, code_mounts=[], options=options) as (plan, targets):
            flags = mac_codex.permission_flags(work, targets, plan,
                executable=Path(sys.executable).resolve(), network=False)
            config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
            rules = config['permissions'][config['default_permissions']]['filesystem']
            if role == 'review':
                assert not logical.exists()
                assert not mac_project.scratch_root(work, attempt).exists()
                assert not any(base.is_relative_to(path) or path.is_relative_to(base) for path in targets)
                assert str(base) not in rules
            for slot in (() if role == 'review' else ('build', 'out')):
                source = (logical / slot).resolve(strict=True)
                grant = max((Path(p) for p in rules if source.is_relative_to(p)), key=lambda p: len(p.parts))
                assert rules[str(grant)] == ('write' if role == 'W' else 'read')
                assert any(source.is_relative_to(p) for p in plan.protected) == (role != 'W')
            assert not (logical / 'build/old').exists()
            other = mac_project.scratch_root(work, 1 - attempt)
            assert not any(other.is_relative_to(slot) for slot in plan.write_slots)
            if execute:
                import subprocess
                from scidiscovery.research_loop import mac_command
                prefix = mac_command.command_prefix(read={work, *targets, *mac_command.python_environment()},
                    write=plan.write_slots, protected=(*plan.protected, *plan.live_readonly))
                probe = """from pathlib import Path
import sys
Path('work/ordinary').write_text('allowed')
try:
    Path(sys.argv[2]).mkdir(exist_ok=True)
    (Path(sys.argv[2]) / 'seed').write_text('forbidden')
except PermissionError:
    pass
else:
    raise AssertionError('another attempt was writable')
if sys.argv[1] == 'review':
    assert not Path('inputs/project').exists()
    try:
        list(Path(sys.argv[3]).iterdir())
    except PermissionError:
        raise SystemExit(0)
    raise AssertionError('neutral review could read the project base')
for name in ('inputs/project/build', 'inputs/project/out'):
    directory = Path(name)
    assert directory.is_dir()
    for path in (directory, directory.resolve(strict=True)):
        if sys.argv[1] == 'W':
            (path / 'authorized').write_text('allowed')
            continue
        try:
            (path / 'unauthorized').write_text('forbidden')
        except PermissionError:
            continue
        raise AssertionError(path)
"""
                subprocess.run([*prefix, sys.executable, '-I', '-c', probe, role, str(other), str(base)],
                               cwd=work, check=True, timeout=10)
                assert (work / 'work/ordinary').read_text() == 'allowed'
            if attempt == 0 and role != 'review':
                (logical / 'build/old').write_bytes(b'previous attempt')
                prior = (logical / 'build/old').resolve()
        mac_input_view.retire(facts['root'], work)
    if role != 'review':
        assert prior.read_bytes() == b'previous attempt'


def test_explicit_additional_write_is_scoped(worker, tmp_path):
    from pathlib import Path
    from scidiscovery.research_loop import mac_codex, native_app_server
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    facts, _ = worker
    extra = tmp_path / 'extra'
    extra.mkdir()
    roots = [str(facts['root'])]
    options = dict(workspace='workspace-write', network=False, web='cached', subagents=True,
                   sandbox_workspace_write=dict(writable_roots=roots))
    def prepare():
        return mac_codex.prepare(facts, code_mounts=[], options=options, executable=Path(sys.executable).resolve())
    with pytest.raises(UnsupportedExecution, match='protected'):
        prepare()
    roots[:] = [str(extra)]
    flags = prepare()
    config = native_app_server.tomllib.loads('\n'.join(flags[1::2]))
    rules = config['permissions'][config['default_permissions']]['filesystem']
    assert rules[str(extra)] == 'write'
    assert str(extra.parent) not in rules
    mac_input_view.retire(facts['root'], facts['work'])


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS retained exec transport')
@pytest.mark.parametrize('resume', [False, True])
def test_retained_exec_preserves_transport_and_scopes_permissions(worker, tmp_path, resume, monkeypatch):
    from scidiscovery.research_loop import backends, budget_notice, native_app_server
    from scidiscovery.research_loop.storage_policy import Deadline
    facts, _ = worker
    work = facts['work']
    binary = tmp_path / 'codex'
    binary.touch(mode=0o700)
    home = tmp_path / 'home'
    home.mkdir()
    backend = backends.Codex(dict(native_launcher_argv=[str(binary)], native_options=None),
                             schema_transport='prompt')
    def inventory(*args, method, **kwargs):
        if method == 'config/read':
            return dict(config=dict(mcp_servers={}))
        assert method == 'skills/list'
        return dict(data=[dict(cwd=str(work), errors=[], skills=[])])
    monkeypatch.setattr(budget_notice, '_metadata_request', inventory)
    profile = dict(model='fixture')
    pending = tmp_path / 'pending'
    args = backend.launch(profile, work, pending, None, 'test')
    if resume:
        args, _ = backend.resume(args, profile, work, pending, None, dict(thread_id='thread-1'))
    info = backend.load_launch_facts(facts['root'], facts['job'], work, home=home, args=args,
        context=Deadline(10), selected_code=[], source_facts=facts, policy=facts['policy'])
    try:
        command = backend.wrap_launch(args, info)
        assert command[:2] == [str(binary), 'exec']
        parsed = native_app_server.invocation(command)
        assert parsed['ignore_user_config'] and parsed['sandbox'] is None
        assert parsed['resumed'] == ('thread-1' if resume else None)
        rules = parsed['config']['permissions']['scid-native']
        assert rules['network']['enabled'] is False
        assert rules['filesystem'][str(work / 'inputs')] == 'read'
    finally:
        info['release_view'](facts['root'], work)


def test_custom_command_network_is_opt_in():
    from scidiscovery.research_loop.mac_command import command_prefix
    for enabled in (False, True):
        profile = command_prefix(read=set(), write=set(), protected=(), network=enabled)[-1]
        assert ('network-outbound' in profile) is enabled
        assert ('mDNSResponder' in profile) is enabled


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS Protocol launch')
@pytest.mark.parametrize('resume', [False, True])
def test_protocol_uses_task_view_and_stdio_without_private_output(scene, tmp_path, resume):
    from scidiscovery.research_loop import backends
    from scidiscovery.research_loop.experiments import UnsupportedExecution

    facts, _ = task_inputs(scene, 'H')
    work, job = facts['work'], facts['job']
    script = tmp_path/'peer.py'
    script.touch()
    settings = dict(native_launcher_argv=[sys.executable, str(script)])
    backend = backends.Protocol(settings)
    args = backend.launch()
    if resume:
        args.extend(['--resume', 'retained-thread'])

    def acquire(argv):
        return backend.load_launch_facts(scene, job, work, home=None, args=argv, context=None,
            selected_code=[], source_facts=facts, policy=settings)

    with pytest.raises(UnsupportedExecution):
        acquire(['/bin/false'])
    assert not mac_input_view.registered(scene, work)
    launch = acquire(args)
    try:
        assert launch['enforcement'] == 'mac_command'
        command = backend.wrap_launch(args, launch)
        assert command[0] == '/usr/bin/sandbox-exec' and command[-len(args):] == args
        assert not any('native-evidence' in arg or 'result.pending.json' in arg for arg in command)
        assert (work/'inputs/global/objective.md').is_file()
        assert backend.prepare_launch(args, work, 1, {}, launch, None)[0] == command
    finally:
        launch['release_view'](scene, work)
    assert not mac_input_view.registered(scene, work)


@pytest.mark.parametrize('project', [False, True])
def test_changed_ready_view_without_scratch_waits_for_reader(worker, monkeypatch, tmp_path, project):
    from scidiscovery.research_loop import project_layout, runtime
    facts, _ = worker
    root, work = facts['root'], facts['work']
    if project:
        base = tmp_path / 'base'
        base.mkdir()
        layout = dict(base_root=str(base), editable=['src'], scratch=[], outputs=[],
                      base_identity=dict(object_format='sha1', commit='a' * 40))
        monkeypatch.setattr(project_layout, 'verify_base', lambda *a, **kw: None)
        facts['job'] = dict(facts['job'], project=layout)
        facts['policy'] = dict(project=layout)
        (work / 'project/src').mkdir(parents=True)
    options = dict(workspace='workspace-write')
    with mac_input_view.task_view(facts, code_mounts=[], options=options):
        pass
    original = root / 'host-runtime/original.txt'
    original.write_text('selected wake output')
    name = Path('work/execution-results/original/outputs/result.txt')
    first = facts['native']['record']
    current = first / 'continuations/001'
    facts['native'].update(record=current, records=(first, current), intent=dict(attempt=1))
    facts['wake'] = [(original, name)]
    state = dict(status='running', reason='original_owner_running')
    def probe(record, binding, **kwargs):
        assert record == first and binding == c.record_ref(root/'jobs/002.json')
        return state
    monkeypatch.setattr(runtime, 'probe_interruption', probe)
    with pytest.raises(ValueError, match='original_owner_running'):
        with mac_input_view.task_view(facts, code_mounts=[], options=options):
            pytest.fail('live reader lost its view')
    assert not (work / name).exists()
    state['status'] = 'stopped'
    with mac_input_view.task_view(facts, code_mounts=[], options=options):
        assert (work / name).samefile(original)
    mac_input_view.retire(root, work)


@pytest.mark.parametrize('names', [('source.py',), ('source.py', 'artifact')])
def test_repair_objects_are_selected_in_both_views(worker, names):
    facts, _ = worker
    work = facts['work']
    objects = {}
    for name in names:
        path = work / 'inputs/repair' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('frozen ' + name)
        original = facts['root'] / name
        original.write_bytes(path.read_bytes())
        objects[name] = dict(path=str(original), size_bytes=path.stat().st_size)
    facts['job'] = dict(facts['job'], engineering_repair=dict(objects=objects))
    from scidiscovery.research_loop import engineering
    facts['repair_inputs'] = engineering.verified_inputs(facts['root'], facts['job'], work)
    path.write_bytes(b'x' * path.stat().st_size)
    with pytest.raises(ValueError, match='Repair input copy changed'):
        engineering.verified_inputs(facts['root'], facts['job'], work)
    path.write_bytes(original.read_bytes())
    mounted = views.load_mount_facts(facts['root'], facts['job'], work, source_facts=facts)
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write')):
        for name in names:
            path = work / 'inputs/repair' / name
            assert (path, path) in mounted['input_mappings']
            assert path.read_text() == 'frozen ' + name
    mac_input_view.retire(facts['root'], work)
    (work / 'inputs/repair/source.py').write_text('changed')
    with pytest.raises(ValueError, match='Repair input copy changed'):
        engineering.verified_inputs(facts['root'], facts['job'], work)


@pytest.mark.parametrize('path', ['/private/tmp', '/private/var/tmp', '/usr/bin', '/sbin',
                                  '/bin', '/dev', '/System/Volumes/Data/PRIVATE/tmp'])
def test_shared_root_and_system_directories_are_protected(path):
    from scidiscovery.research_loop import mac_paths
    assert mac_paths.overlaps_system(mac_paths.collision_key(path))
    assert not mac_paths.overlaps_system(mac_paths.collision_key('/private/tmp/user-owned'))
