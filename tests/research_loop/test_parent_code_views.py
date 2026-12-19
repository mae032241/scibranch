"""One frozen parent tree and an accepted-only Git history, through native mounts."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
from execution_fixtures import execution_registry

from scidiscovery.research_loop import (
    code_versions, contracts as c, experiments as e, handoff_state, history,
    native, originals, shared_input_views as views,
)
from test_cli_end_to_end_continuity import (
    _bind_local_config, _prepare_w_instance, _registered_nomination_original, _seal_w_step,
)
from test_history_handoff import finish


def _git(repository, *arguments, check=True):
    git = shutil.which('git', path=os.defpath)
    assert git, 'Parent-code tests require host Git'
    return subprocess.run([git, '--git-dir=' + str(repository), *arguments],
        env=dict(PATH=os.defpath, HOME=os.devnull, XDG_CONFIG_HOME=os.devnull,
            GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, LC_ALL='C'),
        capture_output=True, text=True, timeout=10, check=check)


def _cleanup(root, exports, *, bridge_stopped=True):
    native._cleanup_code_exports(root, exports, launch_started=False, process=None,
        cleanup=None, bridge_stopped=bridge_stopped)


def _workspace(root, step):
    work = c.workspace(root, step)
    for name in ('inputs', 'work', 'artifacts'):
        (work / name).mkdir(parents=True, exist_ok=True)
    return work


def _capture(root, step, call, code, entry='main.py', selection='directory'):
    return code_versions.capture(root, step=step, call_id=call, code_root=code,
        entry=entry, selection=selection, logical_root='code')


@pytest.fixture
def parent_scene(tmp_path, monkeypatch, execution_registry):
    """Real accepted control files and Git; observation publication is synthetic.

    The mocked publication boundaries supply accepted observations and their
    material-list metadata. Originals still use the normal resolver and binding.
    """
    root = _prepare_w_instance(tmp_path)
    parent = c.build_job(root, 1, 'W', [])
    work, config, _ = _bind_local_config(root, 1, parent)
    code = work / 'code'
    code.mkdir(exist_ok=True)
    rows, candidates, versions, proofs = [], [], {}, {}
    for index, (call, entry, candidate, status) in enumerate((
            ('0001', 'main.py', True, 'known_success'),
            ('0002', 'visco.py', False, 'known_success'),
            ('0003', 'main.py', True, 'known_success'),
            ('0004', 'main.py', True, 'known_success'),
            ('0005', 'main.py', False, 'known_success')), 1):
        (code / entry).write_text(f'VALUE = {index}\n', encoding='utf-8')
        version = _capture(root, 1, call, code, entry)
        versions[call] = version
        accepted = dict(call_id=call, scope=config['scope'], code_version=version,
            source_script=str(code / entry), interface=config['execution_interface'])
        path = root / f'host-recovery/parent-code-fixture/{call}/accepted.json'
        c.write(path, accepted)
        path.chmod(0o400)
        proof = history._managed_proof(root, path, e.proof(path))
        proofs[call] = proof
        rows.append(dict(call_id=call, scope=config['scope'], status=status,
            accepted=proof, originals=[], outputs=[]))
        if candidate:
            candidates.append(dict(id=f'local-001-{call}-001', evidence=[dict(
                path=f'inputs/parents/001/experiments/{call}/outputs/model.bin')]))
    observed = dict(managed_calls=rows, candidates=candidates)
    owner = originals.node(root, 1)
    producers = {1: dict(owner=owner, job=parent,
        seal=dict(observations={'path': 'synthetic-observation'}, materials=[]))}
    observations = {1: observed}

    def observation(source, job, seal, *, controls_only=False, **kwargs):
        assert controls_only is True
        assert source.step == job['step']
        return observations[job['step']]

    monkeypatch.setattr(history, 'validate_observation_original', observation)
    monkeypatch.setattr(handoff_state, 'load_material_sources', lambda root, refs, *, sources, **kw: sources)
    monkeypatch.setattr('scidiscovery.research_loop.skill_supply.native_mounts', lambda *a: [])
    # This view intentionally has an empty accepted prefix: only supplied
    # producer facts, never an incidental filesystem scan, select code.
    job = dict(parent, step=2, role='A', direct_refs=[], direct_materials=[],
        material_refs=[dict(list_ref=dict(step=1))], selected_inputs=[])
    target = _workspace(root, 2)
    scene = SimpleNamespace(root=root, parent=parent, work=work, code=code, job=job,
        target=target, config=config, producers=producers, observations=observations,
        observed=observed, rows=rows, versions=versions, proofs=proofs)
    yield scene
    for step in (2, 3, 4, 9):
        code_versions.cleanup_history_repo(root, view_step=step)
    for step, call in [(1, name) for name in versions] + [(3, 'later')]:
        code_versions.cleanup_export(root, step=step, call_id=call)


def _facts(scene, job=None, *, target_work=None):
    job = scene.job if job is None else job
    return views.load_source_facts(scene.root, job, scene.target,
        target_work=target_work, include_wake=False, material_sources=scene.producers)


def _entries(bundle):
    return [(row['step'], row['call_id'], row['code_version'])
        for row in bundle['history_commits']]


def test_source_facts_expand_one_latest_candidate_and_one_history_repo(parent_scene):
    scene = parent_scene
    facts = _facts(scene)
    bundle = facts['parent_code_bundle']
    assert bundle['latest']['call_id'] == '0004'
    assert bundle['latest']['candidates'] == ['local-001-0004-001']
    assert [row['call_id'] for row in bundle['history_commits']] == list(scene.versions)
    assert [row['call_id'] for row in bundle['candidate_versions']] == ['0001', '0003', '0004']
    selection = views.selected_code_from_facts(facts)
    assert len(selection) == 2
    assert [row[3] for row in selection] == [scene.target / 'inputs/code', scene.target / 'inputs/code.git']
    assert selection[0][:3] == (1, '0004', scene.versions['0004'])
    assert selection[1][1] == views.HISTORY_CODE_CALL_ID
    assert selection[1][2]['entries'] == _entries(bundle)
    exports = []
    mounts = views.materialize_selected_code(scene.root, selection, exports=exports)
    try:
        assert len(mounts) == 2 and all(len(row) == 4 for row in mounts)
        assert (mounts[0][0] / 'main.py').read_text() == 'VALUE = 4\n'
        assert not (mounts[0][0] / '.git').exists()
        plan = views.input_plan_from_facts(facts, code_mounts=mounts)
        assert [(row.source, row.destination, row.kind) for row in plan
                if row.kind in {'code', 'code_history'}] == [
            (*mounts[0][:2], 'code'), (*mounts[1][:2], 'code_history')]
        # This is the real mount-fact owner and its selection consistency check.
        mounted = views.load_mount_facts(scene.root, scene.job, scene.target,
            source_facts=facts, selected_code=mounts, include_skills=False)
        arguments = views.mount_arguments_from_facts(mounted)
        for source, destination, _, _ in mounts:
            index = arguments.index(str(source))
            assert arguments[index - 1:index + 2] == ['--ro-bind', str(source), str(destination)]
        assert arguments[-2:] == ['--remount-ro', str(scene.target / 'inputs')]
        assert _git(mounts[1][0], 'rev-parse', 'HEAD').stdout.strip() == scene.versions['0004']['commit']
        assert _git(mounts[1][0], 'show', scene.versions['0002']['commit'] + ':visco.py').stdout == 'VALUE = 2\n'
    finally:
        _cleanup(scene.root, exports)
    assert all(not source.exists() for source, *_ in mounts)


@pytest.mark.parametrize('role,purpose', [
    ('A', 'delivery_review'), ('W', 'delivery_correction'),
    ('W', 'resume_research'), ('H', 'worker_consultation'),
])
def test_all_standalone_consumers_receive_same_two_paths(parent_scene, role, purpose):
    scene = parent_scene
    job = dict(scene.job, role=role, purpose=purpose)
    facts = _facts(scene, job, target_work=Path('/task'))
    selected = views.selected_code_from_facts(facts)
    assert len(selected) == 2
    assert [item[3] for item in selected] == [Path('/task/inputs/code'), Path('/task/inputs/code.git')]
    mapping = {f'local-001-{call}-001': f'W001-C{index:03d}/artifacts/model.bin'
        for index, call in enumerate(('0001', '0003', '0004'), 1)}
    job = dict(job, history=dict(job['history'], candidate_references=mapping))
    frozen = c._frozen_code_view(scene.root, job, producers=scene.producers)
    assert frozen['history_git'] == 'inputs/code.git' and frozen['commit_count'] == 5
    assert frozen['latest']['path'] == 'inputs/code'
    assert frozen['latest']['candidates'] == ['W001-C003/artifacts/model.bin']
    assert 'local-001-' not in json.dumps(frozen)
    assert 'frozen_code' in c._whitelist_task_view(job, dict(frozen_code=frozen))
    if purpose == 'worker_consultation':
        job = dict(job, consultation_question='Which accepted revision resolves the retained gap?',
            evidence_return=dict(role='W', step=1))
    task = c._science_view(job, scene.root, parent_sources={}, policy=c.settings(scene.root),
        qualified_materials=[], execution_fact_view=None, material_sources=scene.producers)
    assert task['frozen_code'] == frozen
    c.write(scene.target / 'science-task.json', task)
    retained = c.read(scene.target / 'science-task.json')
    assert retained['frozen_code'] == frozen
    views.validate_task_from_facts(job, retained)


def test_lineage_keeps_both_worker_steps_and_selects_newer_candidate(parent_scene):
    scene = parent_scene
    code = _workspace(scene.root, 3) / 'code'
    code.mkdir()
    (code / 'main.py').write_text('VALUE = 30\n')
    version = _capture(scene.root, 3, 'later', code)
    # The owner boundary supplies a second accepted W after an A handoff.
    # Its configuration binding remains an independently tested acceptance seam.
    accepted_path = scene.root / 'host-recovery/later-accepted.json'
    c.write(accepted_path, dict(code_version=version, interface=scene.config['execution_interface']))
    accepted_path.chmod(0o400)
    proof = history._managed_proof(scene.root, accepted_path, e.proof(accepted_path))
    scene.producers[3] = dict(owner=originals.node(scene.root, 1), job=dict(step=3, role='W'),
        seal=dict(observations={}, materials=[]))
    scene.producers[3]['owner'] = SimpleNamespace(step=3)
    scene.observations[3] = dict(managed_calls=[dict(call_id='later', status='known_success', accepted=proof)],
        candidates=[dict(id='local-003-later-001', evidence=[dict(
            path='inputs/parents/003/experiments/later/outputs/model.bin')])])
    # Resolve only this synthetic producer; real step-one controls retain their
    # normal resolver and configuration validation.
    from unittest.mock import patch
    original_resolve, original_binding = originals.resolve_ref, e._code_version_binding
    def resolve(owner, ref):
        return accepted_path if getattr(owner, 'step', None) == 3 else original_resolve(owner, ref)
    def binding(config, accepted, *, source=None):
        if getattr(source, 'step', None) == 3:return scene.root
        return original_binding(config, accepted, source=source)
    with patch.object(originals, 'resolve_ref', resolve), patch.object(e, '_code_version_binding', binding):
        facts = _facts(scene, dict(scene.job, step=4,
            material_refs=[dict(list_ref=dict(step=1)), dict(list_ref=dict(step=3))]))
        capped = views.parent_code_bundle(scene.root, scene.job,
            producers=scene.producers, max_commits=2)
        assert [(row['step'], row['call_id']) for row in capped['history_commits']] == [
            (1, '0005'), (3, 'later')]
    bundle = facts['parent_code_bundle']
    assert bundle['latest']['step'] == 3 and bundle['latest']['call_id'] == 'later'
    assert [row['step'] for row in bundle['history_commits']] == [1, 1, 1, 1, 1, 3]
    repo = code_versions.materialize_history_repo(scene.root, view_step=4, entries=_entries(bundle))
    assert _git(repo, 'tag').stdout.splitlines() == [
        *[f'step-001/{call}' for call in scene.versions], 'step-003/later']
    assert _git(repo, 'show', version['commit'] + ':main.py').stdout == 'VALUE = 30\n'


def test_no_candidates_prefers_latest_successful_worker_call(parent_scene):
    scene = parent_scene
    scene.observed['candidates'] = []
    scene.rows[-1]['status'] = 'known_failed'
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert bundle['latest']['call_id'] == '0004'
    assert len(bundle['history_commits']) == 5 and bundle['candidate_versions'] == []
    for row in scene.rows:row['status'] = 'known_failed'
    assert views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers)['latest']['call_id'] == '0005'


@pytest.mark.parametrize('retirement', [dict(status='not_submitted'),
    dict(retirement={'path': 'retired-original'})])
def test_retired_calls_never_enter_history_or_latest(parent_scene, retirement):
    scene = parent_scene
    scene.rows[3].update(retirement)
    scene.rows[4].update(retirement)
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert [row['call_id'] for row in bundle['history_commits']] == ['0001', '0002', '0003']
    assert bundle['latest']['call_id'] == '0003'
    repo = code_versions.materialize_history_repo(scene.root, view_step=2, entries=_entries(bundle))
    assert _git(repo, 'tag').stdout.splitlines() == [f'step-001/{call}' for call in ('0001', '0002', '0003')]
    scene.observed['candidates'] = []
    assert views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers)['latest']['call_id'] == '0003'


def test_fallback_prefers_known_failure_over_newer_unknown(parent_scene):
    scene = parent_scene
    scene.observed['candidates'] = []
    for row in scene.rows:row['status'] = 'unknown'
    scene.rows[1]['status'] = 'known_failed'
    assert views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers)['latest']['call_id'] == '0002'


def test_history_cap_stops_before_resolving_older_accepted_calls(parent_scene, monkeypatch):
    scene = parent_scene
    original_resolve = originals.resolve_ref
    opened = []
    def resolve(owner, proof):
        opened.append(proof['path'])
        assert proof['path'] in {scene.proofs[call]['snapshot'] for call in ('0004', '0005')}
        return original_resolve(owner, proof)
    monkeypatch.setattr(originals, 'resolve_ref', resolve)
    bundle = views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers, max_commits=2)
    assert [row['call_id'] for row in bundle['history_commits']] == ['0004', '0005']
    assert len(opened) == 2


def test_parent_code_selection_and_history_materialization_respect_deadline(parent_scene):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    class Expired:
        def remaining_seconds(self):
            raise TimeoutError('expired test deadline')
    with pytest.raises(TimeoutError, match='expired test deadline'):
        views.parent_code_bundle(scene.root, scene.job, producers=scene.producers, context=Expired())
    with pytest.raises(TimeoutError, match='expired test deadline'):
        code_versions.materialize_history_repo(scene.root, view_step=2, entries=entries, context=Expired())


@pytest.mark.parametrize('owner', ['source', 'mount', 'wrap', 'selected'])
def test_parent_code_producers_forward_the_original_deadline(parent_scene, monkeypatch, owner):
    scene = parent_scene
    context = code_versions.Deadline(60)
    def load(root, refs, *, sources, **kwargs):
        sources.update(scene.producers)
        return sources
    def bundle(*args, **kwargs):
        assert kwargs['context'] is context
        raise TimeoutError('parent received original deadline')
    monkeypatch.setattr(handoff_state, 'load_material_sources', load)
    monkeypatch.setattr(views, 'parent_code_bundle', bundle)
    monkeypatch.setattr(views, 'ensure_capability', lambda **kwargs: '/usr/bin/bwrap')
    loaders = dict(source=views.load_source_facts, mount=views.load_mount_facts,
        wrap=views.load_wrap_facts, selected=views.selected_code_mounts)
    with pytest.raises(TimeoutError, match='parent received original deadline'):
        loaders[owner](scene.root, scene.job, scene.target, context=context)


def test_history_cap_prioritizes_recent_steps_and_preserves_call_order(parent_scene):
    scene = parent_scene
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers, max_commits=2)
    assert [row['call_id'] for row in bundle['history_commits']] == ['0004', '0005']
    assert bundle['latest']['call_id'] == '0004'
    scene.rows.append(scene.rows[0])
    assert len(views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers)['history_commits']) == 5


def test_history_is_one_independent_pack_with_no_unaccepted_objects_and_reentry(parent_scene, monkeypatch):
    scene = parent_scene
    (scene.code / 'main.py').write_text('UNACCEPTED_SECRET = 901\n')
    unaccepted = _capture(scene.root, 1, 'aborted', scene.code)
    private = scene.root / 'host-runtime/code-versions/repository.git'
    secret_blob = _git(private, 'rev-parse', unaccepted['commit'] + ':main.py').stdout.strip()
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    commands, original_git = [], code_versions._git
    def git(private, arguments, **kwargs):
        commands.append(arguments)
        return original_git(private, arguments, **kwargs)
    monkeypatch.setattr(code_versions, '_git', git)
    repo = code_versions.materialize_history_repo(scene.root, view_step=2, entries=_entries(bundle),
        head_commit=bundle['latest']['commit'])
    assert sum(command[0] == 'pack-objects' for command in commands) == 1
    assert sum(command[0] == 'update-ref' for command in commands) == 1
    assert sum(tuple(command) == ('rev-parse', '--show-object-format') for command in commands) == 1
    assert sum(tuple(command) == ('rev-parse', '--is-bare-repository') for command in commands) == 1
    assert _git(repo, 'rev-parse', '--is-bare-repository').stdout.strip() == 'true'
    assert not (repo / 'objects/info/alternates').exists()
    assert len([name for name in os.listdir(repo / 'objects/pack') if name.endswith('.pack')]) == 1
    assert _git(repo, 'tag').stdout.splitlines() == [f'step-001/{call}' for call in scene.versions]
    for oid in (unaccepted['commit'], secret_blob):
        assert _git(repo, 'cat-file', '-e', oid, check=False).returncode != 0
    assert stat.S_IMODE(repo.stat().st_mode) == 0o555
    assert stat.S_IMODE((repo / 'HEAD').stat().st_mode) == 0o444
    inode, head_inode = repo.stat().st_ino, (repo / 'HEAD').stat().st_ino
    assert code_versions.materialize_history_repo(scene.root, view_step=2, entries=_entries(bundle),
        head_commit=bundle['latest']['commit']) == repo
    assert (repo.stat().st_ino, (repo / 'HEAD').stat().st_ino) == (inode, head_inode)
    assert _git(repo, 'rev-parse', 'HEAD').stdout.strip() == scene.versions['0004']['commit']
    code_versions.cleanup_history_repo(scene.root, view_step=2)
    code_versions.cleanup_history_repo(scene.root, view_step=2)
    assert not repo.exists()


@pytest.mark.parametrize('tamper', ['tags', 'head', 'mode', 'alternates', 'symlink', 'fifo'])
def test_history_reuse_fails_closed_without_replacing_tampered_repo(parent_scene, tamper):
    scene = parent_scene
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=_entries(bundle))
    inode = repo.stat().st_ino
    repo.chmod(0o755)
    unexpected = repo / 'unexpected'
    if tamper == 'tags':
        refs = repo / 'packed-refs'
        refs.chmod(0o644)
        refs.write_text('')
        refs.chmod(0o444)
    elif tamper == 'head':
        head = repo / 'HEAD'
        head.chmod(0o644)
        head.write_text(scene.versions['0001']['commit'] + '\n')
        head.chmod(0o444)
    elif tamper == 'mode':
        (repo / 'HEAD').chmod(0o644)
    elif tamper == 'alternates':
        info = repo / 'objects/info'
        info.chmod(0o755)
        (info / 'alternates').write_text('/unselected/objects\n')
        (info / 'alternates').chmod(0o444)
        info.chmod(0o555)
    elif tamper == 'symlink':
        unexpected.symlink_to(scene.code / 'main.py')
    else:
        os.mkfifo(unexpected)
    repo.chmod(0o555)
    try:
        with pytest.raises(ValueError, match='Private history code view differs from the selected commits'):
            code_versions.materialize_history_repo(scene.root, view_step=9, entries=_entries(bundle))
        assert repo.stat().st_ino == inode
    finally:
        if tamper in {'symlink', 'fifo'}:
            repo.chmod(0o755)
            unexpected.unlink()


@pytest.mark.parametrize('mismatch', ['entries', 'head'])
def test_history_reuse_rejects_a_different_selection(parent_scene, mismatch):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    inode = repo.stat().st_ino
    with pytest.raises(ValueError, match='Private history code view differs from the selected commits'):
        code_versions.materialize_history_repo(scene.root, view_step=9,
            entries=entries[:-1] if mismatch == 'entries' else entries,
            head_commit=entries[0][2]['commit'] if mismatch == 'head' else None)
    assert repo.stat().st_ino == inode


def test_history_publication_race_reuses_the_published_repository(parent_scene, monkeypatch):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    rename, published = os.rename, []
    def publish(source, destination, **kwargs):
        rename(source, destination, **kwargs)
        if destination == 'code.git':
            path = scene.root / 'host-runtime/code-versions/views/009/code.git'
            published.append(path.stat().st_ino)
            raise FileExistsError(errno.EEXIST, 'another publisher won')
    monkeypatch.setattr(os, 'rename', publish)
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    assert published == [repo.stat().st_ino]
    assert list(repo.parent.iterdir()) == [repo]


@pytest.mark.parametrize('kind', ['symlink', 'fifo'])
def test_history_cleanup_rejects_nonregular_entries(parent_scene, kind):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    repo.chmod(0o755)
    unexpected = repo / 'unexpected'
    if kind == 'symlink':unexpected.symlink_to(scene.code / 'main.py')
    else:os.mkfifo(unexpected)
    try:
        with pytest.raises(ValueError, match='Private history view contains a non-regular entry'):
            code_versions.cleanup_history_repo(scene.root, view_step=9)
        assert unexpected.lstat()
        assert (scene.code / 'main.py').read_text() == 'VALUE = 5\n'
    finally:
        repo.chmod(0o755)
        unexpected.unlink()


def test_history_reuse_rejects_extra_unaccepted_loose_object(parent_scene):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    objects_dir = repo / 'objects'
    objects_dir.chmod(0o755)
    try:
        added = subprocess.run(['git', '--git-dir=' + str(repo), 'hash-object', '-w', '--stdin'],
            input='UNACCEPTED_LOOSE_BLOB\n', capture_output=True, text=True, check=True).stdout.strip()
        fanout = objects_dir / added[:2]
        blob = fanout / added[2:]
        blob.chmod(0o444)
        fanout.chmod(0o555)
        objects_dir.chmod(0o555)
        with pytest.raises(ValueError, match='Private history code view differs from the selected commits'):
            code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    finally:
        code_versions.cleanup_history_repo(scene.root, view_step=9)


def test_failed_history_build_removes_staging_and_can_retry(parent_scene, monkeypatch):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    original_git = code_versions._git
    def git(private, arguments, **kwargs):
        if arguments[0] == 'index-pack':raise ValueError('synthetic history import failure')
        return original_git(private, arguments, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(code_versions, '_git', git)
        with pytest.raises(ValueError, match='synthetic history import failure'):
            code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    parent = scene.root / 'host-runtime/code-versions/views/009'
    assert not parent.exists() or list(parent.iterdir()) == []
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    assert _git(repo, 'tag').stdout.splitlines() == [f'step-001/{call}' for call in scene.versions]


def test_history_cleanup_does_not_follow_a_replaced_repository_symlink(parent_scene, tmp_path):
    scene = parent_scene
    entries = _entries(views.parent_code_bundle(scene.root, scene.job, producers=scene.producers))
    repo = code_versions.materialize_history_repo(scene.root, view_step=9, entries=entries)
    code_versions.cleanup_history_repo(scene.root, view_step=9)
    repo.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    sentinel = outside / 'keep'
    sentinel.write_text('keep')
    repo.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match='Private history view contains a non-regular entry'):
            code_versions.cleanup_history_repo(scene.root, view_step=9)
        assert sentinel.read_text() == 'keep'
    finally:
        repo.unlink(missing_ok=True)


@pytest.mark.parametrize('change', [dict(formal_review={'subject': 'exact'}),
    dict(project={'base_root': '/project'}), dict(role='E')])
def test_ineligible_tasks_do_not_open_parent_observations(parent_scene, monkeypatch, change):
    scene = parent_scene
    monkeypatch.setattr(history, 'validate_observation_original',
        lambda *a, **kw: pytest.fail('Ineligible task opened parent code'))
    assert views.parent_code_bundle(scene.root, dict(scene.job, **change), producers=scene.producers) is None


def test_legacy_calls_and_project_parents_are_omitted(parent_scene):
    scene = parent_scene
    for proof in scene.proofs.values():
        path = originals.resolve_ref(scene.producers[1]['owner'], dict(proof, path=proof['snapshot']))
        value = c.read(path)
        value.pop('code_version')
        path.chmod(0o600)
        c.write(path, value)
    # This fixture intentionally changes the accepted-control boundary, so
    # replace its proof with the newly declared exact original, never bypass it.
    for row in scene.rows:
        path = scene.root / row['accepted']['snapshot']
        row['accepted'] = history._managed_proof(scene.root, path, e.proof(path))
    assert views.parent_code_bundle(scene.root, scene.job, producers=scene.producers) is None
    assert views.selected_code_from_facts(_facts(scene)) == []
    scene.producers[1]['job'] = dict(scene.parent, project={})
    assert views.parent_code_bundle(scene.root, scene.job, producers=scene.producers) is None


def test_legacy_frozen_task_without_optional_frozen_code_still_validates(tmp_path, execution_registry):
    root = _prepare_w_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work = c.workspace(root, 1)
    task = c.read(work / 'science-task.json')
    task.pop('frozen_code', None)
    assert c._validate_task_view(root, work, job, view=task) == task
    views.validate_task_from_facts(job, task)


def test_unselected_cached_producer_does_not_change_code_facts(parent_scene):
    scene = parent_scene
    before = _facts(scene)['parent_code_bundle']
    # Cached direct parents and recovery producers are not additional selections.
    scene.producers[90] = dict(owner=None, job=dict(step=90, role='W'), seal=dict(materials=[]))
    assert _facts(scene)['parent_code_bundle'] == before
    job = dict(scene.job, material_refs=[])
    assert _facts(scene, job)['parent_code_bundle'] is None
    assert c._frozen_code_view(scene.root, job, producers=scene.producers) is None


def test_invalid_completion_declarations_do_not_become_candidates(parent_scene):
    scene = parent_scene
    scene.observed['candidates'] = []
    scene.rows[-1].update(result_protocol=e.LOCAL_RESULT_PROTOCOL,
        execution=dict(result=dict(status='available', candidates=[dict(artifact='../invalid')],
            outputs=[], metrics=[])))
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert bundle['latest']['call_id'] == '0005'
    assert bundle['candidate_versions'] == []


def test_sidecar_registration_and_archived_output_proof_identify_their_calls(parent_scene):
    scene = parent_scene
    scene.observed['candidates'] = []
    scene.rows[0]['candidate_registrations'] = [dict(sequence=1,
        declaration=dict(artifact='artifacts/registered.bin', label='Registered after completion'))]
    archived = 'host-history/objects/exact-output-original'
    scene.rows[2]['outputs'] = [dict(name='archived.bin', path='/original/output.bin', snapshot=archived)]
    scene.observed['candidates'] = [dict(id='local-001-0001-001', evidence=[]),
        dict(id='local-001-0003-001', evidence=[dict(snapshot=archived)])]
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert [(row['call_id'], row['candidates']) for row in bundle['candidate_versions']] == [
        ('0001', ['local-001-0001-001']), ('0003', ['local-001-0003-001'])]
    assert bundle['latest']['call_id'] == '0003'


@pytest.mark.parametrize('kind', ['invalid', 'rejected', 'duplicate'])
def test_unobserved_candidate_registrations_do_not_crash_or_fabricate_candidates(parent_scene, kind):
    scene = parent_scene
    scene.observed['candidates'] = []
    declaration = dict(artifact='../invalid' if kind == 'invalid' else 'artifacts/model.bin')
    scene.rows[-1]['candidate_registrations'] = [dict(sequence=1, declaration=declaration)]
    if kind == 'duplicate':
        scene.rows[-1]['candidate_registrations'].append(dict(sequence=2, declaration=declaration))
    if kind == 'rejected':scene.rows[-1]['status'] = 'known_failed'
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert bundle['candidate_versions'] == []
    assert all(row['candidates'] == [] for row in bundle['history_commits'])
    frozen = c._frozen_code_view(scene.root, scene.job, producers=scene.producers)
    assert frozen['versions'] == []
    assert not frozen['latest'].get('candidates')


@pytest.mark.parametrize('status,duplicate', [('known_failed', False), ('known_success', True)])
def test_registration_needs_success_and_unique_declaration_even_for_observed_id(parent_scene, status, duplicate):
    scene = parent_scene
    row = scene.rows[-1]
    row['status'] = status
    registration = dict(sequence=1, declaration=dict(artifact='artifacts/model.bin'))
    row['candidate_registrations'] = [registration] * (2 if duplicate else 1)
    scene.observed['candidates'] = [dict(id='local-001-0005-001', evidence=[])]
    assert views.parent_code_bundle(scene.root, scene.job,
        producers=scene.producers)['candidate_versions'] == []


@pytest.mark.parametrize('evidence', ['path', 'completed', 'snapshot'])
def test_shared_cas_snapshot_does_not_attribute_candidate_to_another_call(parent_scene, evidence):
    scene = parent_scene
    shared = 'host-history/objects/same-bytes'
    scene.rows[0]['outputs'] = [dict(path='/exact/call-one/model.bin', snapshot=shared)]
    scene.rows[3]['outputs'] = [dict(path='/exact/call-four/model.bin', snapshot=shared)]
    completed = dict(path='host-history/completed/call-one', sha256='a' * 64)
    scene.rows[0]['completed'] = completed
    scene.rows[3]['completed'] = dict(path='host-history/completed/call-four', sha256='b' * 64)
    proof = dict(snapshot=shared)
    if evidence == 'path':proof['path'] = '/exact/call-one/model.bin'
    if evidence == 'completed':proof = dict(completed)
    scene.observed['candidates'] = [dict(id='observer-original', evidence=[proof])]
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert [row['call_id'] for row in bundle['candidate_versions']] == ([] if evidence == 'snapshot' else ['0001'])
    assert bundle['latest']['call_id'] == ('0005' if evidence == 'snapshot' else '0001')


def test_inherited_observer_candidate_uses_origin_key_and_public_reference(parent_scene, monkeypatch):
    from scidiscovery.research_loop import candidate_refs
    scene = parent_scene
    local_owner = scene.producers[1]['owner']
    inherited = SimpleNamespace(step=1, inherited=True, origin_identity=local_owner.origin_identity)
    scene.producers[1]['owner'] = inherited
    resolve, binding = originals.resolve_ref, e._code_version_binding
    monkeypatch.setattr(originals, 'resolve_ref', lambda owner, proof: resolve(local_owner, proof))
    monkeypatch.setattr(e, '_code_version_binding',
        lambda config, accepted, *, source=None: binding(config, accepted, source=local_owner))
    raw = 'observer-same-id-as-child'
    canonical = candidate_refs.origin_candidate(inherited.origin_identity, raw)
    scene.observed['candidates'] = [dict(id=raw, evidence=[dict(
        path='inputs/parents/001/experiments/0001/outputs/model.bin')])]
    bundle = views.parent_code_bundle(scene.root, scene.job, producers=scene.producers)
    assert bundle['latest']['candidates'] == [canonical]
    job = dict(scene.job, history=dict(scene.job['history'],
        candidate_references={canonical: 'W001-C001', raw: 'W002-C001'}))
    frozen = c._frozen_code_view(scene.root, job, producers=scene.producers)
    assert frozen['latest']['candidates'] == ['W001-C001']
    assert raw not in json.dumps(frozen) and canonical not in json.dumps(frozen)


def test_partial_producer_cache_is_filled_without_mutating_caller(parent_scene, monkeypatch):
    scene = parent_scene
    supplied, loads = {}, []
    def load(root, refs, *, sources):
        loads.append(sources)
        sources.update(scene.producers)
        return sources
    monkeypatch.setattr(handoff_state, 'load_material_sources', load)
    scene.observed['candidates'] = []
    assert c._frozen_code_view(scene.root, scene.job, producers=supplied)['commit_count'] == 5
    assert len(loads) == 1 and supplied == {}


def test_author_closeout_retains_its_own_selection_without_parent_code(parent_scene, monkeypatch):
    from scidiscovery.research_loop import author_closeout
    scene = parent_scene
    author = dict(entries=[])
    monkeypatch.setattr(views, '_load_native_facts', lambda *args, **kwargs: dict(
        intent=dict(author_context_version=1, author_closeout_science_context={'path': 'exact-author-context'}),
        input_policy=dict(policy={})))
    monkeypatch.setattr(author_closeout, 'load_science_context_facts', lambda *args, **kwargs: author)
    monkeypatch.setattr(views, 'parent_code_bundle',
        lambda *args, **kwargs: pytest.fail('Author closeout opened ordinary parent code'))
    facts = _facts(scene)
    assert facts['author'] is author
    assert facts['parent_code'] == [] and facts['parent_code_history'] is None
    assert views.selected_code_from_facts(facts) == []


def test_logical_original_resolves_latest_tree_without_materializing_history(parent_scene, monkeypatch):
    scene = parent_scene
    facts = _facts(scene)
    monkeypatch.setattr(views, 'load_source_facts', lambda *args, **kwargs: facts)
    monkeypatch.setattr(code_versions, 'materialize_history_repo',
        lambda *args, **kwargs: pytest.fail('Logical original materialized unrelated history'))
    path = views.logical_original(scene.root, scene.job, scene.target / 'inputs/code/main.py')
    assert path == scene.root / 'host-runtime/code-versions/exports/001/0004/tree/main.py'
    assert path.read_text() == 'VALUE = 4\n'
    assert views.logical_original(scene.root, scene.job, scene.target / 'inputs/code.git/HEAD') is None


def test_frozen_preview_caps_candidate_metadata_at_newest_sixteen(parent_scene, monkeypatch):
    scene = parent_scene
    rows = [dict(step=1, call_id=f'call-{19-index}', commit=f'{index:040x}', entry='main.py',
        selection='directory', tag=f'step-001/{index:04d}', candidates=[f'local-001-{index:04d}-001'])
        for index in range(1, 19)]
    bundle = dict(latest=dict(rows[-1], path='inputs/code'), history_commits=rows, candidate_versions=rows)
    monkeypatch.setattr(views, 'parent_code_bundle', lambda *args, **kwargs: bundle)
    mapping = {row['candidates'][0]: f'W001-C{index:03d}/artifacts/model.bin'
        for index, row in enumerate(rows, 1)}
    job = dict(scene.job, history=dict(scene.job['history'], candidate_references=mapping))
    view = c._frozen_code_view(scene.root, job, producers=scene.producers)
    assert view['commit_count'] == 18 and view['versions_omitted_count'] == 2
    assert [row['call_id'] for row in view['versions']] == [row['call_id'] for row in rows[-16:]]
    assert view['latest']['candidates'] == ['W001-C018/artifacts/model.bin']
    assert 'local-001-' not in json.dumps(view)


def test_pi_namespace_accepts_tree_and_history_mounts(parent_scene, tmp_path, monkeypatch):
    from scidiscovery.research_loop import pi_namespace
    scene = parent_scene
    home, auth = tmp_path / 'pi-home', tmp_path / 'pi-auth'
    (home / 'sessions').mkdir(parents=True)
    auth.mkdir()
    monkeypatch.setattr(pi_namespace, 'agent_directory', lambda: auth)
    # Test projection of already accepted code without a capability subprocess.
    monkeypatch.setattr(views, 'ensure_capability', lambda **kwargs: '/usr/bin/bwrap')
    policy = dict(native_options=dict(workspace='workspace-write', network=True,
        web='disabled', subagents=False), native_launcher_argv=[sys.executable],
        experiment_mode='local', project=None)
    facts = _facts(scene)
    facts['policy'] = policy
    exports = []
    mounts = views.materialize_selected_code(scene.root,
        views.selected_code_from_facts(facts), exports=exports)
    try:
        projected = pi_namespace.load_facts(scene.root, scene.job, scene.target,
            policy=policy, native_home=home, native_argv=[sys.executable],
            context=None, selected_code=mounts, source_facts=facts)
        expected = {scene.target / 'inputs/code', scene.target / 'inputs/code.git'}
        assert expected.issubset({path for path, _ in projected['mounts']['input_mappings']})
        command = pi_namespace.wrap_from_facts(projected,
            [*projected['rpc_prefix'], '--', sys.executable])
        for source, target, _, _ in mounts:
            index = command.index(str(source))
            assert command[index - 1:index + 2] == ['--ro-bind', str(source), str(target)]
    finally:
        _cleanup(scene.root, exports)


@pytest.mark.process_e2e
@pytest.mark.skipif(shutil.which('bwrap') is None, reason='bwrap is absent')
def test_real_bwrap_nested_file_code_can_be_copied_and_recaptured(parent_scene, monkeypatch):
    scene = parent_scene
    (scene.code / 'sub').mkdir()
    (scene.code / 'sub/main.py').write_text('NESTED = True\n')
    version = _capture(scene.root, 1, 'nested', scene.code, entry='sub/main.py', selection='file')
    scene.versions['nested'] = version
    # Exercise the frozen-view consumer with an explicitly supplied nested
    # file binding. Current submission policy emits basename-only file entries;
    # that separate acceptance boundary is unchanged by this mount regression.
    entry = dict(step=1, call_id='nested', code_version=version, commit=version['commit'],
        entry='sub/main.py', selection='file', file_entry=True, tag='step-001/nested',
        status='known_success', candidates=['local-001-nested-001'])
    bundle = dict(latest=dict(entry, path='inputs/code/sub/main.py'),
        history_commits=[entry], candidate_versions=[entry])
    monkeypatch.setattr(views, 'parent_code_bundle', lambda *args, **kwargs: bundle)
    frozen = c._frozen_code_view(scene.root, dict(scene.job,
        history=dict(scene.job['history'], candidate_references={
            'local-001-nested-001': 'W001-C006/artifacts/model.bin'})), producers=scene.producers)
    assert frozen['latest']['path'] == 'inputs/code/sub/main.py'
    assert 'Latest frozen code is at inputs/code/sub/main.py.' in frozen['read_hint']
    facts, exports = _facts(scene), []
    mounts = views.materialize_selected_code(scene.root,
        views.selected_code_from_facts(facts), exports=exports)
    (scene.target / 'code').mkdir(exist_ok=True)
    try:
        wrap = views.load_wrap_facts(scene.root, scene.job, scene.target,
            source_facts=facts, selected_code=mounts)
        probe = ('from pathlib import Path; import subprocess; '
            'assert Path("inputs/code/sub/main.py").read_text()=="NESTED = True\\n"; '
            'subprocess.run(["cp","-r","inputs/code/.","code/"],check=True); '
            'assert not Path("code/.git").exists(); '
            'assert not Path("code/sub/.git").exists()')
        command = views.wrap_from_facts(wrap, [sys.executable, '-I', '-c', probe])
        result = subprocess.run(command, cwd=scene.target, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        copied = _capture(scene.root, 2, 'copied', scene.target / 'code', entry='sub/main.py')
        assert copied['entry'] == 'sub/main.py'
        assert _git(scene.root / 'host-runtime/code-versions/repository.git',
            'ls-tree', '-r', '--name-only', copied['commit']).stdout.splitlines() == ['sub/main.py']
    finally:
        _cleanup(scene.root, exports)


def _managed_parent(tmp_path, capsys, monkeypatch, *, selection):
    """Publish four real accepted calls, including a non-candidate exploration."""
    from scidiscovery.research_loop import experiment_client, local_experiments, worker_execution_bridge as bridge
    root = _prepare_w_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, _, config_path = _bind_local_config(root, 1, job)
    code = work / ('code/branch' if selection == 'directory' else 'code')
    code.mkdir(parents=True, exist_ok=True)
    sibling = code / 'private-draft.py'
    sibling.write_text('SIBLING_DRAFT = True\n')
    versions, calls, contents = {}, [], {}

    def launch(config, accepted, command, cwd):
        target = local_experiments.artifact_directory(config, accepted['call_id'])
        target.mkdir(parents=True, exist_ok=True)
        link = Path(cwd) / 'artifacts'
        link.symlink_to(target)
        return command, cwd, lambda *args: link.unlink(missing_ok=True)

    token = bridge._LOCAL_LAUNCH.set(launch)
    try:
        for index, (entry, candidate) in enumerate((
                ('main.py', True), ('visco.py', False), ('main.py', True), ('main.py', True)), 1):
            script = code / entry
            content = (f'VALUE = {index}\nfrom pathlib import Path\n'
                f'Path("artifacts/model.bin").write_bytes(b"model-{index}")\n')
            script.write_text(content)
            arguments = ['--config', str(config_path), 'run', '--script', str(script), '--new-plan',
                '--experiment-dir', str(work / f'experiments/case-{index}')]
            if index == 1:arguments += ['--declare', 'baseline', '--question', 'Does the retained model work?']
            else:arguments += ['--mechanism', 'w001.baseline']
            if selection == 'directory':arguments += ['--code-dir', str(code)]
            if candidate:arguments += ['--register', 'artifacts/model.bin']
            # Existing file-only accepted histories remain supported. Reuse the
            # owner's real single-file selection policy with the local adapter;
            # capture, accepted records, observations and mounts are unchanged.
            with monkeypatch.context() as patch:
                if selection == 'file':
                    observe = experiment_client._observe_code_selection
                    def single_file(*args, **kwargs):
                        return observe(*args, **dict(kwargs, debug_probe=True, experiment_directory=None))
                    patch.setattr(experiment_client, '_observe_code_selection', single_file)
                assert e.main(arguments) == 0
            launched = json.loads(capsys.readouterr().out)
            calls.append(launched['call_id'])
            contents[launched['call_id']] = content
    finally:
        bridge._LOCAL_LAUNCH.reset(token)
    _seal_w_step(root, 1, dict(summary='Four accepted local calls',
        scientific_result='Three candidate revisions and one exploratory call are retained.',
        limitations=['Synthetic files, no model or solver'], stage_intent='decision',
        candidate_nominations=dict(representatives=[dict(mechanism_ref='w001.baseline',
            candidate='W001-C004/artifacts/model.bin', reason='Latest retained fixture revision')],
            extras=[], gaps=[])))
    owner = originals.node(root, 1)
    seal = c.read(c.host_record(work) / 'result-identity.json')
    observed = history.validate_observation_original(owner, job, seal, controls_only=True)
    for row in observed['managed_calls']:
        accepted = c.read(originals.resolve_ref(owner, dict(row['accepted'], path=row['accepted']['snapshot'])))
        versions[row['call_id']] = accepted['code_version']
    return SimpleNamespace(root=root, work=work, code=code, calls=calls,
        versions=versions, contents=contents, sibling=sibling)


_BWRAP_PROBE = r'''
import errno,json,pathlib,subprocess,sys
spec=json.loads(sys.argv[1]);root=pathlib.Path('inputs/code');repo=pathlib.Path('inputs/code.git')
assert (root/'main.py').read_text()==spec['latest_bytes']
assert not (root/'.git').exists()
def git(*args,check=True):
 p=subprocess.run(['git','--git-dir='+str(repo),*args],capture_output=True,text=True,timeout=5)
 if check:assert p.returncode==0,(args,p.stdout,p.stderr)
 return p
assert git('show',spec['first']+':main.py').stdout==spec['first_bytes']
assert git('show',spec['exploratory']+':visco.py').stdout==spec['exploratory_bytes']
assert 'VALUE = 1' in git('diff',spec['first'],spec['latest']).stdout
assert 'VALUE = 4' in git('diff',spec['first'],spec['latest']).stdout
assert git('tag').stdout.splitlines()==spec['tags']
assert git('cat-file','-e',spec['unaccepted'],check=False).returncode!=0
assert git('rev-parse','HEAD').stdout.strip()==spec['latest']
assert not (repo/'objects/info/alternates').exists()
for path in (root/'main.py',repo/'HEAD',root/'new.py',repo/'new-ref'):
 try:path.write_text('changed')
 except OSError as error:
  assert error.errno in (errno.EROFS,errno.EACCES,errno.EPERM),error
 else:raise AssertionError('Frozen code was writable: '+str(path))
if spec['selection']=='file':
 assert not (root/'private-draft.py').exists()
 for commit in spec['commits']:
  names=git('ls-tree','-r','--name-only',commit).stdout.splitlines()
  assert len(names)==1,names
  assert 'private-draft.py' not in names
print('parent code namespace verified')
'''


@pytest.mark.process_e2e
@pytest.mark.skipif(shutil.which('bwrap') is None, reason='bwrap is absent')
@pytest.mark.parametrize('role', ['A', 'W'])
@pytest.mark.parametrize('selection', ['directory', 'file'])
def test_real_bwrap_parent_history_is_frozen_readonly_and_cleaned(
        tmp_path, capsys, monkeypatch, execution_registry, role, selection):
    from scidiscovery.research_loop import delivery_review
    scene = _managed_parent(tmp_path, capsys, monkeypatch, selection=selection)
    root = scene.root
    job = c.build_job(root, 2, 'A', [1],
        evidence_return=delivery_review.make('delivery_review', 1, 0))
    if role == 'W':
        finish(root, 2, 'A', [1], action='continue_w')
        job = c.build_job(root, 3, 'W', [1, 2],
            evidence_return=delivery_review.make('delivery_correction', 2, 1))
    work = c.workspace(root, job['step'])
    task = c.read(work / 'science-task.json')
    frozen = task['frozen_code']
    assert frozen['latest']['path'] == ('inputs/code' if selection == 'directory' else 'inputs/code/main.py')
    assert frozen['latest']['candidates'] == ['W001-C004/artifacts/model.bin']
    assert frozen['commit_count'] == 4
    assert [version['call_id'] for version in frozen['versions']] == [scene.calls[i] for i in (0, 2, 3)]
    assert 'local-001-' not in json.dumps(frozen)
    assert c.science_view(job, root)['frozen_code'] == frozen
    (scene.code / 'main.py').write_text('UNACCEPTED_AFTER_CAPTURE = True\n')
    unaccepted = _capture(root, 1, 'unaccepted-after-capture', scene.code,
        selection=selection)
    monkeypatch.setattr('scidiscovery.research_loop.skill_supply.native_mounts', lambda *args: [])
    facts = views.load_source_facts(root, job, work)
    selected = views.selected_code_from_facts(facts)
    assert len(selected) == 2
    exports = []
    mounts = views.materialize_selected_code(root, selected, exports=exports)
    try:
        # Both representations must survive edits made after their capture.
        (scene.code / 'main.py').write_text('MUTABLE_DRAFT_CHANGED_AGAIN = True\n')
        wrap = views.load_wrap_facts(root, job, work, source_facts=facts, selected_code=mounts)
        first, exploratory, _, latest = scene.calls
        spec = dict(selection=selection, first=scene.versions[first]['commit'],
            exploratory=scene.versions[exploratory]['commit'], latest=scene.versions[latest]['commit'],
            first_bytes=scene.contents[first], exploratory_bytes=scene.contents[exploratory],
            latest_bytes=scene.contents[latest], unaccepted=unaccepted['commit'],
            commits=[version['commit'] for version in scene.versions.values()],
            tags=[f'step-001/{call}' for call in sorted(scene.calls)])
        command = views.wrap_from_facts(wrap, [sys.executable, '-I', '-c', _BWRAP_PROBE, json.dumps(spec)])
        result = subprocess.run(command, cwd=work, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'parent code namespace verified' in result.stdout
        _cleanup(root, exports, bridge_stopped=False)
        assert all(source.exists() for source, *_ in mounts)
    finally:
        _cleanup(root, exports)
    assert not (root / f'host-runtime/code-versions/exports/001/{latest}/tree').exists()
    assert not (root / f'host-runtime/code-versions/views/{job["step"]:03d}/code.git').exists()


def test_fork_inherits_git_objects_and_resolves_public_candidate_without_job_mapping(
        tmp_path, capsys, monkeypatch, execution_registry):
    from scidiscovery.research_loop import controller, fork_runtime, fork_service
    from test_fork_consumer_recovery import complete
    from test_fork_execution import remove_parent_controls
    root, parent_work, _, canonical = _registered_nomination_original(
        tmp_path, capsys, monkeypatch, generation='current', reference='exact')
    expected = (parent_work / 'code/baseline.py').read_bytes()
    finish(root, 2, 'A', [1], action='continue_w')
    with controller._writer(root):pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=30, max_steps=2)
    preview = fork_service.preview(root, 2, child, budget=limits)
    fork_service.create(root, 2, child, budget=limits,
        expected_preview_id=preview['preview_id'], operation_id='parent-code-view-fork')
    selected_job = fork_runtime.build_selected_job(child, 2)
    # Fork creation prepares the selected node for a new local attempt. Seal
    # that attempt before constructing its successor, using the thin native
    # completion fixture and the original scientific advice as authored data.
    complete(child, selected_job, c.read(c.host_record(c.workspace(root, 2)) / 'science-output.json'))
    # The next local node must resolve accepted historical handles through its
    # inherited prefix even though no legacy job mapping is supplied.
    job = c.build_job(child, 3, 'W', [1, 2])
    work = c.workspace(child, 3)
    without_mapping = dict(job, history=dict(job['history']))
    without_mapping['history'].pop('candidate_references', None)
    frozen = c.science_view(without_mapping, child)['frozen_code']
    assert frozen['latest']['candidates'] == ['W001-C001/artifacts/model.bin']
    assert canonical not in json.dumps(frozen) and 'local-001-' not in json.dumps(frozen)
    remove_parent_controls(root, child)
    shutil.rmtree(root / 'host-runtime/code-versions/repository.git')
    (parent_work / 'code/baseline.py').write_bytes(b'changed parent draft\n')
    facts = views.load_source_facts(child, job, work)
    selected = views.selected_code_from_facts(facts)
    assert len(selected) == 2
    exports = []
    mounts = views.materialize_selected_code(child, selected, exports=exports)
    try:
        latest = frozen['latest']
        source = mounts[0][0]
        assert source.is_relative_to(child / 'host-runtime/code-versions/exports')
        assert (source if source.is_file() else source / 'baseline.py').read_bytes() == expected
        repository = mounts[1][0]
        assert repository.is_relative_to(child / 'host-runtime/code-versions/views')
        assert not (repository / 'objects/info/alternates').exists()
        assert _git(repository, 'show', latest['commit'] + ':baseline.py').stdout.encode() == expected
        mounted = views.load_mount_facts(child, job, work, source_facts=facts,
            selected_code=mounts, include_skills=False)
        assert len([path for path, _ in mounted['input_mappings']
            if path in {work / latest['path'], work / 'inputs/code.git'}]) == 2
    finally:
        _cleanup(child, exports)
    assert all(not source.exists() for source, *_ in mounts)
