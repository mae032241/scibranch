"""Fork accounting and frozen recovery validation; no model or solver runs."""
import copy
import json
import shutil
from pathlib import Path

import pytest

from execution_fixtures import execution_registry

from scidiscovery.research_loop import (accepted_budget, budget, contracts as c, controller,
    fork_runtime, fork_service, native, role_share)
from test_history_handoff import finish
from test_native_execution_inputs import chain, late_call


def prepared(tmp_path, *, storage=None, final=None, public_identity=None):
    public = tmp_path / 'public'
    public.mkdir(exist_ok=True)
    root = storage or tmp_path / 'child'
    controller.prepare(root, public / 'unused-objective', public, ['fixture-never-launch'],
        max_tokens=100, max_seconds=20, max_steps=2, model='fixture', reasoning_effort='high',
        objective_text='Keep the exact original research objective.\n', _identity_root=final,
        _public_identity_root=public_identity)
    return root


def test_staged_prepare_freezes_final_generated_objective_identity(tmp_path):
    final = tmp_path / 'published'
    root = prepared(tmp_path, storage=tmp_path / 'staged', final=final,
        public_identity=final / 'host-runtime/fork/public')
    settings = c.settings(root)
    source = c.read(root / settings['source_provenance']['path'])
    assert source['globals'][0]['origin']['path'] == str(final / 'project/global/objective.md')
    assert settings['public_root'] == str(final / 'host-runtime/fork/public')
    assert not final.exists()
    assert not (root / 'host-started.json').exists()
    assert not (root / 'native-evidence').exists()
    root.rename(final)
    from scidiscovery.research_loop import qualification
    assert qualification._sources(final) == source


def test_staged_prepare_preserves_supplied_external_original_identity(tmp_path):
    public = tmp_path / 'public'
    public.mkdir()
    original = public / 'objective.md'
    original.write_text('An exact externally supplied original.')
    root, final = tmp_path / 'stage', tmp_path / 'final'
    controller.prepare(root, original, public, ['fixture-never-launch'], max_tokens=100,
        max_seconds=20, max_steps=2, model='fixture', reasoning_effort='high', _identity_root=final)
    source = c.read(root / c.settings(root)['source_provenance']['path'])
    assert source['globals'][0]['origin']['path'] == str(original)


def high_source(tmp_path):
    """A supported, accepted sparse task; no native process or Git fixture."""
    public = tmp_path / 'public'
    public.mkdir()
    root = tmp_path / 'parent'
    controller.prepare(root, public / 'unused-objective', public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=60, max_steps=202, model='fixture', reasoning_effort='high',
        objective_text='Keep the exact original research objective.\n',
        search_policy=None, experiment_mode='external')
    c.build_job(root, 200, 'H', [])
    # The real fork source guard requires the retained controller lock, even
    # when the selected original was prepared but never submitted.
    with controller._writer(root):
        pass
    return root


def _assert_job_write_interruption_recovers(root, step, build, monkeypatch):
    """Interrupt the real publisher after its job write, regardless of ordering."""
    job_path = root / 'jobs' / f'{step:03d}.json'
    work = c.workspace(root, step)
    members = (job_path, work / 'science-task.json',
        c.host_record(work) / 'science-result.schema.json')
    write = c.write
    interrupted = []

    class PublicationInterrupted(BaseException):
        pass

    def after_job_write(path, value, *args, **kwargs):
        result = write(path, value, *args, **kwargs)
        if Path(path) == job_path:
            # Keep the actual published bytes; do not emulate a saved job or
            # assume whether the task view/schema precede this write.
            interrupted.append(job_path.read_bytes())
            raise PublicationInterrupted()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(c, 'write', after_job_write)
        with pytest.raises(PublicationInterrupted):
            build()
    assert len(interrupted) == 1
    assert job_path.read_bytes() == interrupted[0]
    assert accepted_budget.read(root)['prepared_count'] == 0

    # File existence alone cannot make an unaccepted draft a prepared task.
    # This is a fresh root retry through the same real preparation entry.
    job = build()
    assert all(path.is_file() for path in members)
    assert c.read(job_path) == c.job_record(job)
    head = accepted_budget.read(root)
    assert head['prepared_count'] == 1
    assert head.current_job['job_ref'] == c.record_ref(job_path)
    frozen = {path: path.read_bytes() for path in members}
    assert build() == job
    assert {path: path.read_bytes() for path in members} == frozen
    assert accepted_budget.read(root)['prepared_count'] == 1


def test_ordinary_job_recovers_after_job_file_publication_interruption(tmp_path, monkeypatch):
    root = prepared(tmp_path)
    _assert_job_write_interruption_recovers(root, 1,
        lambda: c.build_job(root, 1, 'H', []), monkeypatch)


def test_fork_job_recovers_after_job_file_publication_interruption(tmp_path, monkeypatch):
    parent = high_source(tmp_path)
    root = tmp_path / 'child'
    allowance = dict(max_tokens=100, max_seconds=20, max_steps=2)
    preview = fork_service.preview(parent, 200, root, budget=allowance)
    fork_service.create(parent, 200, root, budget=allowance,
        expected_preview_id=preview['preview_id'], operation_id='interrupted-job-publication')
    _assert_job_write_interruption_recovers(root, 200,
        lambda: fork_runtime.build_selected_job(root, 200), monkeypatch)


def _publication_target(tmp_path, kind):
    if kind == 'ordinary':
        root = prepared(tmp_path)
        return root, 1, lambda: c.build_job(root, 1, 'H', [])
    parent = high_source(tmp_path)
    root = tmp_path / 'child'
    allowance = dict(max_tokens=100, max_seconds=20, max_steps=2)
    preview = fork_service.preview(parent, 200, root, budget=allowance)
    fork_service.create(parent, 200, root, budget=allowance,
        expected_preview_id=preview['preview_id'], operation_id='accepted-publication-check')
    return root, 200, lambda: fork_runtime.build_selected_job(root, 200)


@pytest.mark.parametrize('kind', ['ordinary', 'fork'])
@pytest.mark.parametrize('member', ['job', 'view', 'schema'])
def test_accepted_job_reopen_rejects_same_size_member_tamper(tmp_path, kind, member):
    root, step, build = _publication_target(tmp_path, kind)
    build()
    work = c.workspace(root, step)
    members = dict(job=root / 'jobs' / f'{step:03d}.json',
        view=work / 'science-task.json',
        schema=c.host_record(work) / 'science-result.schema.json')
    path = members[member]
    original = path.read_bytes()
    # A valid JSON whitespace substitution leaves the parsed task identical.
    # Only the exact accepted bytes, rather than a rebuilt view, can reject it.
    assert original.endswith(b'\n')
    altered = original[:-1] + b' '
    assert len(altered) == len(original) and altered != original
    assert json.loads(altered) == json.loads(original)
    # Detach a possible shared-original hardlink before corrupting this member.
    path.unlink()
    path.write_bytes(altered)
    with pytest.raises(ValueError):
        build()
    assert accepted_budget.read(root)['prepared_count'] == 1
    assert not (c.host_record(work) / 'native-intent.json').exists()


def test_fork_reopen_reuses_accepted_view_without_display_reconstruction(tmp_path, monkeypatch):
    from scidiscovery.research_loop import fork_sources
    root, step, build = _publication_target(tmp_path, 'fork')
    job = build()
    work = c.workspace(root, step)
    members = (root / 'jobs' / f'{step:03d}.json', work / 'science-task.json',
        c.host_record(work) / 'science-result.schema.json')
    frozen = {path: path.read_bytes() for path in members}

    def forbidden(*args, **kwargs):
        pytest.fail('Reopening an accepted task rebuilt its frozen display')

    original_selection = fork_sources.selected_task
    selections = []

    def select_once(root, **options):
        selections.append(Path(root))
        return original_selection(root, **options)

    monkeypatch.setattr(fork_runtime, '_selected_science_view', forbidden)
    monkeypatch.setattr(fork_sources, 'selected_task', select_once)
    assert build() == job
    assert selections == [root]
    assert {path: path.read_bytes() for path in members} == frozen
    assert accepted_budget.read(root)['prepared_count'] == 1
    assert budget.used_steps(root) == 1


def test_nested_fork_selected_task_reads_each_accepted_task_once(tmp_path, monkeypatch):
    from scidiscovery.research_loop import fork_sources, originals

    root, step, build = _publication_target(tmp_path, 'fork')
    parent = Path(build()['fork_source']['job']['origin_identity']['settings_ref']['path']).parent
    with controller._writer(root):
        pass
    child = tmp_path / 'nested'
    limits = dict(max_tokens=100, max_seconds=20, max_steps=2)
    preview = fork_service.preview(root, step, child, budget=limits)
    fork_service.create(root, step, child, budget=limits,
        expected_preview_id=preview['preview_id'], operation_id='nested-read-count')

    original_acceptance = originals.task_acceptance
    original_members = originals.sealed_task_members
    acceptances = []
    members = []

    def read_acceptance(source):
        acceptances.append(Path(source.original_root))
        return original_acceptance(source)

    def read_members(source, event, **options):
        members.append(Path(source.original_root))
        return original_members(source, event, **options)

    monkeypatch.setattr(originals, 'task_acceptance', read_acceptance)
    monkeypatch.setattr(originals, 'sealed_task_members', read_members)
    selected = fork_sources.selected_task(child)
    assert selected['job']['step'] == step
    assert Path(selected['task_origin'].original_root) == parent
    assert acceptances == members == [root, parent]


@pytest.mark.parametrize('kind', ['ordinary', 'fork'])
def test_job_accept_durable_before_head_recovers_exactly_once(tmp_path, monkeypatch, kind):
    root, step, build = _publication_target(tmp_path, kind)
    install = accepted_budget._install_indexes
    interrupted = []

    class HeadPublicationInterrupted(BaseException):
        pass

    def after_indexes(path, event):
        result = install(path, event)
        if event['kind'] == 'job_accept':
            # The existing publisher has durably saved this event and its
            # indexes, but has not yet installed the new accepted head.
            original = root / 'control-ledger' / f'{event["seq"]:06d}.json'
            assert c.read(original)['kind'] == 'job_accept'
            assert c.read(root / accepted_budget.HEAD)['prepared_count'] == 0
            interrupted.append(original)
            raise HeadPublicationInterrupted()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(accepted_budget, '_install_indexes', after_indexes)
        with pytest.raises(HeadPublicationInterrupted):
            build()
    assert len(interrupted) == 1
    original_event = interrupted[0].read_bytes()
    job = build()
    assert build() == job
    assert interrupted[0].read_bytes() == original_event
    head = accepted_budget.read(root)
    assert head['prepared_count'] == 1
    assert head.current_job['job_ref'] == c.record_ref(root / 'jobs' / f'{step:03d}.json')
    assert budget.used_steps(root) == 1


def test_fork_guidance_recovers_after_accept_before_apply(tmp_path, monkeypatch):
    from scidiscovery.research_loop import user_guidance
    root, step, build = _publication_target(tmp_path, 'fork')
    guidance = user_guidance.submit(root, 'Keep this next-task advice exactly once.',
        target='H', scope='next')
    identity = guidance['guidance_id']
    guidance_path = user_guidance._path(root, identity)
    write_application = user_guidance.write_application
    interrupted = []

    class GuidanceApplicationInterrupted(BaseException):
        pass

    def before_apply(actual_root, updates):
        if Path(actual_root) == root and identity in updates:
            assert updates[identity] == dict(guidance, status='applied',
                applied_step=step, applied_role='H')
            head = accepted_budget.read(root)
            assert head['prepared_count'] == 1
            assert head.current_job['step'] == step
            assert c.read(guidance_path)['status'] == 'pending'
            interrupted.append(head.current_job['job_ref'])
            raise GuidanceApplicationInterrupted()
        return write_application(actual_root, updates)

    with monkeypatch.context() as patch:
        patch.setattr(user_guidance, 'write_application', before_apply)
        with pytest.raises(GuidanceApplicationInterrupted):
            build()
    assert len(interrupted) == 1
    assert c.read(guidance_path)['status'] == 'pending'
    assert accepted_budget.read(root)['prepared_count'] == 1
    assert budget.used_steps(root) == 1
    write = c.write
    applications = []

    def record_application(path, value, *args, **kwargs):
        if Path(path) == guidance_path:
            applications.append(copy.deepcopy(value))
        return write(path, value, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(c, 'write', record_application)
        route = fork_runtime.bootstrap(root)['route']
        head = accepted_budget.read(root)
        raw = c.read_accepted_job(root, step, head=head)
        job = controller._check_job(root, head.base, step, route['role'], route['parents'],
            route.get('instruction', ''), route.get('evidence_return'),
            route.get('correction_request'), route.get('author_correction'),
            route.get('supervision_request'), head=head, raw=raw)
        assert build() == job
    applied = c.read(guidance_path)
    assert applied['status'] == 'applied'
    assert applied['applied_step'] == step and applied['applied_role'] == 'H'
    assert applications == [applied]
    assert [row for row in job['user_guidance'] if row['guidance_id'] == identity] == [applied]
    assert accepted_budget.read(root)['prepared_count'] == 1
    assert budget.used_steps(root) == 1


@pytest.mark.parametrize('member', ['job', 'view', 'schema'])
def test_native_gate_rejects_tampered_accepted_task_before_intent(tmp_path, monkeypatch, member):
    root, step, build = _publication_target(tmp_path, 'ordinary')
    build()
    work = c.workspace(root, step)
    members = dict(job=root / 'jobs' / f'{step:03d}.json',
        view=work / 'science-task.json',
        schema=c.host_record(work) / 'science-result.schema.json')
    path = members[member]
    original = path.read_bytes()
    assert original.endswith(b'\n')
    altered = original[:-1] + b' '
    assert len(altered) == len(original) and json.loads(altered) == json.loads(original)
    path.unlink()
    path.write_bytes(altered)

    def forbidden(*args, **kwargs):
        pytest.fail('Tampered accepted task reached the native runtime launcher')

    monkeypatch.setattr(native.runtime, 'start', forbidden)
    with pytest.raises(ValueError):
        native.execute_native(root, step)
    if member in {'job', 'schema'}:
        with pytest.raises(ValueError):
            c.accept_current_inventory(root, step)
    assert not (c.host_record(work) / 'native-intent.json').exists()
    head = accepted_budget.read(root)
    assert head['prepared_count'] == 1 and head['dispatch_count'] == 0


def test_high_logical_labels_do_not_consume_child_action_allowance(tmp_path, monkeypatch):
    parent = high_source(tmp_path)
    root = tmp_path / 'child'
    allowance = dict(max_tokens=100, max_seconds=20, max_steps=2)
    preview = fork_service.preview(parent, 200, root, budget=allowance)
    assert preview['status'] == 'fork_preview_ready'
    fork_service.create(parent, 200, root, budget=allowance,
        expected_preview_id=preview['preview_id'], operation_id='first-high-label')
    assert fork_runtime.bootstrap(root)['next_step'] == 200
    assert budget.used_steps(root) == 0
    assert budget.task_step_available(root, 200)
    assert budget.ceilings(root) == allowance
    assert native.usage(root)['observed_tokens'] == 0
    assert not (root / 'host-started.json').exists()
    assert not (root / 'jobs').exists()

    class FirstLaunchReached(BaseException):
        pass

    reached = []
    def before_native(actual_root, step, *, launch=False):
        assert actual_root == root and step == 200 and launch is True
        job = c.read_job(root / 'jobs/200.json')
        head = accepted_budget.read(root)
        assert job['role'] == 'H' and job['fork_source']['job']['path'] == 'jobs/200.json'
        assert head.current_job['job_ref'] == c.record_ref(root / 'jobs/200.json')
        assert head.current_job['status'] == 'prepared' and head['prepared_count'] == 1
        assert budget.used_steps(root) == 1
        assert budget.ceilings(root) == allowance
        assert not (root / 'native-evidence/200/native-intent.json').exists()
        reached.append(step)
        raise FirstLaunchReached()

    root.joinpath('pause.request').unlink()
    with monkeypatch.context() as patch:
        patch.setattr(controller, '_native_call', before_native)
        with pytest.raises(FirstLaunchReached):
            controller.run(root)
    assert reached == [200]
    assert budget.closeout_state(root)['begin'] is None
    consumed = budget.status_snapshot(root)['consumed_seconds']
    assert 0 <= consumed <= allowance['max_seconds']

    # Finish the accepted original with the ordinary stopped, filesystem-only
    # fixture. Re-preparing that selected job cannot reset any child spending.
    finish(root, 200, 'H', [], action='analyze')
    assert native.usage(root)['observed_tokens'] == 10
    assert role_share.usage(root, 200)['H'] == 10
    fork_runtime.build_selected_job(root, 200)
    assert budget.used_steps(root) == 1
    assert budget.task_step_available(root, 201)
    assert budget.status_snapshot(root)['consumed_seconds'] >= consumed
    c.build_job(root, 201, 'A', [200])
    assert budget.used_steps(root) == 2
    assert not budget.task_step_available(root, 202)
    assert native.usage(root)['observed_tokens'] == 10
    assert budget.ceilings(root) == allowance
    assert budget._selection_accounts_job(root, {'step': 201}, 2)
    assert not budget._selection_accounts_job(root, {'step': 201}, 1)


def test_nonfork_high_logical_label_still_uses_ordinary_step_ceiling(tmp_path):
    root = high_source(tmp_path)
    budget.amend(root, max_steps=2, authorization_note='Reduce future ordinary work.',
        authorization_statement='Keep prepared originals; authorize at most two logical steps.')
    assert not budget.task_step_available(root, 200)
    assert budget.used_steps(root) == 200
    # Idempotent job acceptance retains the original nonfork accounting fact.
    c.build_job(root, 200, 'H', [])
    assert not budget.task_step_available(root, 200)
    assert not budget.task_step_available(root, 201)
    assert budget.historical_step_limit(root) >= 200
    assert not (root / 'native-evidence/200/native-intent.json').exists()


@pytest.mark.parametrize('reported', [False, True], ids=['unknown-meter', 'known-lower-bound'])
def test_usage_keeps_high_original_after_ceiling_reduction_and_unknown_meter(tmp_path, monkeypatch, reported):
    root = high_source(tmp_path)
    budget.amend(root, max_steps=2, max_tokens=8, max_seconds=10,
        authorization_note='Reduce future ceilings without refunding originals.',
        authorization_statement='Retain all original work and lower bounds.')
    record = root / 'native-evidence/200'
    intent = dict(step=200, task_ref=c.record_ref(root / 'jobs/200.json'))
    accepted_budget.accept_native(root, 200, record, intent)
    if reported:
        c.write(record / 'usage.json', dict(input_tokens=7, cached_input_tokens=2, output_tokens=3))
    # The exact accepted current attempt is the sole live observation. Neither
    # orphan discovery nor historical replay may manufacture its accounting.
    assert budget.execution_blocked(root)
    originals = [root / accepted_budget.HEAD, root / 'jobs/200.json', record / 'native-intent.json']
    if reported:
        originals.append(record / 'usage.json')
    retained = {path: path.read_bytes() for path in originals}
    def forbidden(*args, **kwargs):
        pytest.fail('Read-only accounting attempted a write, scan or ledger replay')
    with monkeypatch.context() as patch:
        patch.setattr(c, 'write', forbidden)
        patch.setattr(budget, 'audit_events', forbidden)
        patch.setattr(Path, 'glob', forbidden)
        patch.setattr(Path, 'iterdir', forbidden)
        meter = native.usage(root)
        assert meter['unknown_steps'] == ([] if reported else [200])
        assert meter['unknown_step_count'] == (0 if reported else 1)
        assert meter['observed_tokens'] == (10 if reported else 0)
        assert meter['cached_input_tokens'] == (2 if reported else 0)
        assert meter['accounting_basis'] == 'observed_lower_bound'
        assert meter['blocking_unknown_steps'] == []
        assert budget.ceilings(root) == dict(max_steps=2, max_tokens=8, max_seconds=10)
        assert not budget.task_step_available(root, 201)
        assert budget.historical_step_limit(root) >= 200
        assert role_share.usage(root, 200)['H'] == (10 if reported else 0)
    assert {path: path.read_bytes() for path in originals} == retained
    # Billing uncertainty and unresolved execution are independent facts; even
    # a reported lower bound does not permit replay of this accepted attempt.
    assert budget.execution_blocked(root)


def test_bootstrap_return_binds_plain_proofs_and_retains_nested_origin():
    origin = dict(goal_id='parent', settings_ref=dict(path='/parent/settings.json'))
    earlier = dict(goal_id='ancestor', settings_ref=dict(path='/ancestor/settings.json'))
    original = dict(kind='formal_review', request=dict(path='request.json', size_bytes=0),
        review=dict(path='review.json', size_bytes=0, origin_identity=earlier))
    bound = fork_runtime._bound_return(original, origin)
    assert bound['request']['origin_identity'] == origin
    assert bound['review']['origin_identity'] == earlier
    assert 'origin_identity' not in original['request']
    assert fork_runtime._bound_return(bound, origin) == bound


@pytest.mark.process_e2e
def test_frozen_terminal_recovery_uses_original_pending_authority_and_query(late_call, tmp_path):
    from scidiscovery import archive_io
    from scidiscovery.research_loop import execution_recovery as recovery, fork_sources, originals
    from scidiscovery.research_loop.execution_resume import _source_path, verify_pending_set
    from test_native_execution_inputs import _approve, _resume
    root, backend, _, call, request, _ = late_call
    _approve(root, request)
    backend.state = 'succeeded'
    assert _resume(root, call)['status'] == 'execution_resume_recorded'
    refs = recovery.prefix(root, 9)
    values = recovery.validate(root, refs)
    assert values[-1]['phase'] == 'terminal' and values[-1]['query'] is not None
    source = originals.node(root, 6)
    # The canonical successor supplies the accepted parent-control closure.
    # Retain this separately validated recovery sequence for archival reading;
    # do not graft it onto an already frozen scientific input cut.
    c.build_job(root, 7, 'A', [6])
    plan = fork_sources.inspect_source(root, 7)
    assert [row['step'] for row in plan['prefix_entries']] == list(range(1, 7))
    # Controls-only validation needs every sealed result envelope, not its
    # scientific original. Promote only these declared opaque projections;
    # all other scientific entries remain uncopied direct-original locators.
    proofs = fork_sources._Closure()
    for ref in refs:
        proofs.control(source, ref)
    for binding in plan['prefix_entries']:
        owner = originals.for_origin(root, binding['origin_identity'], step=binding['step'])
        seal = c.read(originals.resolve_ref(owner, binding['seal_ref']))
        proofs.control_proof(owner, seal['result_ref'])
    entries = {fork_sources._key(row['origin_identity'], row['path'], row): row
        for row in plan['entries']}
    for key, entry in proofs.entries.items():
        if key not in entries or entries[key]['visibility'] != 'host_proof':
            entries[key] = entry
    paths = dict(plan['source_paths'])
    paths.update(proofs.paths)
    frozen_root = tmp_path / 'frozen-recovery'
    store = frozen_root / originals.FORK_DIRECTORY
    # This is NONADMISSION archival proof, not child publication. Keep real
    # fork blockers intact and prove the admission copier still rejects them.
    if plan['blocked_reasons']:
        with pytest.raises(ValueError, match='unresolved original effects'):
            fork_sources.copy_source(plan, store)
    for key, path in paths.items():
        entry = entries[key]
        copied = store / entry['storage_path']
        archive_io.copy_original(Path(path), copied, dict(entry, kind='file'))
        if originals.requires_host_proof_digest(entry):
            digest = originals._content_digest(copied)
            assert entry.get('content_sha256', digest) == digest
            entry['content_sha256'] = digest
    manifest = {key: value for key, value in plan.items() if key not in fork_sources.SOURCE_LOCATORS}
    manifest['entries'] = list(entries.values())
    snapshot = originals._snapshot(manifest)
    frozen = originals._snapshot_source(store, snapshot, source.origin_identity, 6)
    shutil.rmtree(root)
    def validate(sequence):
        chains = {}
        for ref, value in zip(refs, sequence):
            recovery._validate_inherited(frozen_root, frozen, dict(ref, origin_identity=source.origin_identity), value, chains)
    validate(values)
    seal = c.read(originals.source_record(frozen, 'result-identity.json'))
    with pytest.raises(ValueError, match='never authorizes dispatch'):
        verify_pending_set(frozen_root, seal, values[-1]['allocation'], source=frozen, unprepared=True)
    allocation = _source_path(frozen, values[-1]['allocation'])
    retained = allocation.read_bytes()
    allocation.unlink()
    with pytest.raises((OSError, ValueError)):
        validate(values)
    allocation.write_bytes(retained)
    altered = copy.deepcopy(values)
    altered[-1]['native_state'] = 'different-original-state'
    with pytest.raises(ValueError, match='query lost its exact'):
        validate(altered)


@pytest.mark.parametrize('name', ['0200.json', '0.json', 'name.json'])
def test_local_job_enumeration_refuses_ambiguous_namespace(tmp_path, name):
    root = prepared(tmp_path)
    c.write(root / 'jobs' / name, {'step': 200, 'role': 'H'})
    with pytest.raises(ValueError, match='namespace'):
        fork_runtime.local_steps(root)


def test_current_fork_projects_the_selected_current_task_without_host_root(tmp_path):
    parent = high_source(tmp_path)
    root = tmp_path / 'child'
    allowance = dict(max_tokens=100, max_seconds=20, max_steps=2)
    preview = fork_service.preview(parent, 200, root, budget=allowance)
    fork_service.create(parent, 200, root, budget=allowance,
        expected_preview_id=preview['preview_id'], operation_id='current-task-view')
    fork_runtime.bootstrap(root)
    job = fork_runtime.build_selected_job(root, 200)
    selected = c.read(c.workspace(parent, 200) / 'science-task.json')
    task = c.read(c.workspace(root, 200) / 'science-task.json')
    assert job['task_view_version'] == c.TASK_VIEW_VERSION == 3
    assert 'public_root' not in task and 'public_root' not in selected
    assert str(parent) not in json.dumps(task) and str(root) not in json.dumps(task)
    # Only fork-authorized overrides differ from the selected current original.
    assert {key: value for key, value in task.items() if key not in {'user_guidance', 'execution_authority',
        'source_restrictions'}} == {key: value for key, value in selected.items()
            if key not in {'user_guidance', 'execution_authority', 'source_restrictions'}}
    from scidiscovery.research_loop import shared_input_views
    shared_input_views.validate_task_from_facts(job, task)
    fork_runtime.validate_selected_job(root, c.workspace(root, 200), job)


@pytest.mark.parametrize('restriction', ['unknown', 'clear', 'qualified_inputs_only'])
def test_fork_view_preserves_frozen_shape_and_exact_restrictions(restriction):
    from scidiscovery.research_loop import shared_input_views
    job = dict(role='W', public_root='/frozen/public', global_materials=[dict(path='objective')],
        direct_refs=[], task_view_version=c.TASK_VIEW_VERSION,
        source_restrictions=dict(restriction=restriction, direct_input_count=0,
            scope='Original restriction instructions.'))
    task = {'role':'W','global':dict(objective='inputs/global/objective.md', updates=[]),'parents':[]}
    restrictions = c.public_source_restrictions(job, job['source_restrictions'])
    if restrictions is not None:task['source_restrictions']=restrictions
    selected=dict(job=copy.deepcopy(job), science_task=copy.deepcopy(task))
    assert fork_runtime._selected_science_view(job, selected=selected, policy={}, qualified=[])==task
    shared_input_views.validate_task_from_facts(job,task)
    selected['science_task']['source_restrictions']['restriction']='tampered'
    with pytest.raises(ValueError,match='source restrictions'):
        fork_runtime._selected_science_view(job, selected=selected, policy={}, qualified=[])
    selected['science_task']=copy.deepcopy(task)
    selected['science_task']['source_restrictions']['direct_input_count']=1
    with pytest.raises(ValueError,match='source restrictions'):
        fork_runtime._selected_science_view(job, selected=selected, policy={}, qualified=[])


@pytest.mark.parametrize('field,value', [
    ('scope',''),('scope','Added instruction.'),('scope',None),('scope',42),
    ('scope',False),('scope',{}),('scope',[]),('direct_input_count',False),
    ('restriction','tampered'),('extra','Added field.'),
])
def test_current_fork_restrictions_remain_exact(field,value):
    job=dict(role='W',task_view_version=3,global_materials=[dict(path='objective')],direct_refs=[],
        source_restrictions=dict(restriction='unknown',direct_input_count=0,scope='Original instruction.'))
    restrictions=c.public_source_restrictions(job,job['source_restrictions'])
    task={'role':'W','global':dict(objective='inputs/global/objective.md',updates=[]),
        'parents':[],'source_restrictions':dict(restrictions,**{field:value})}
    selected=dict(job=copy.deepcopy(job),science_task=task)
    with pytest.raises(ValueError,match='source restrictions'):
        fork_runtime._selected_science_view(job,selected=selected,policy={},qualified=[])


@pytest.mark.parametrize('version', [None, 2])
def test_first_fork_build_rejects_old_source_before_configuration_binding(tmp_path, monkeypatch, version):
    from scidiscovery.research_loop import configuration_updates, fork_sources
    root=tmp_path/'child'
    selected=dict(job=dict(step=200,role='H'))
    if version is not None:selected['job']['task_view_version']=version
    monkeypatch.setattr(fork_sources,'selected_task',lambda *_:selected)
    monkeypatch.setattr(configuration_updates,'bind_new_job_facts',lambda *a,**kw:
        pytest.fail('Unsupported task froze configuration'))
    with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
        fork_runtime.build_selected_job(root,200)
    assert not root.exists()


@pytest.mark.parametrize('version', [None, 2])
def test_fork_closeout_phase_rejects_old_source_before_ledger_write(tmp_path, monkeypatch, version):
    from scidiscovery.research_loop import fork_sources
    job=dict(step=200,role='A',final_only=True)
    if version is not None:job['task_view_version']=version
    monkeypatch.setattr(accepted_budget,'read',lambda *_:dict(prefix=dict(cutoff=199),closeout=None))
    monkeypatch.setattr(fork_sources,'selected_task',lambda *_:dict(job=job))
    monkeypatch.setattr(budget,'begin_closeout',lambda *a,**kw:pytest.fail('Unsupported task wrote closeout phase'))
    with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
        fork_runtime.ensure_phase(tmp_path,dict(next_step=200))


def test_completed_fork_bootstrap_does_not_readmit_historical_selected_job(tmp_path,monkeypatch):
    from scidiscovery.research_loop import fork_sources
    monkeypatch.setattr(accepted_budget,'read',lambda *_:dict(prefix=dict(cutoff=202),closeout=None))
    monkeypatch.setattr(fork_sources,'selected_task',lambda *_:pytest.fail('Reopened a sealed ancestor'))
    fork_runtime.ensure_phase(tmp_path,dict(next_step=200))


def test_selected_fork_rejects_unregistered_global_alias(tmp_path):
    root, step, build = _publication_target(tmp_path, 'fork')
    job = build()
    work = c.workspace(root, step)
    alias = work / job['global_materials'][0]['path']
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(tmp_path / 'missing-original')
    with pytest.raises((ValueError, OSError)):
        fork_runtime.validate_selected_job(root, work, job)


@pytest.mark.parametrize('mac_child', [True, False])
def test_selected_fork_uses_child_project_layout(mac_child):
    project = dict(base_root='/project-base', editable=['src'], scratch=[], outputs=[])
    original = dict(role='W', task_view_version=c.TASK_VIEW_VERSION, project=project,
        global_materials=[dict(path='objective')], direct_refs=[])
    job = copy.deepcopy(original)
    (job if mac_child else original)['project_view'] = 'macos_links_v1'
    task = {'role': 'W', 'global': dict(objective='inputs/global/objective.md', updates=[]),
            'parents': [], 'project': c.project_view(original)}
    view = fork_runtime._selected_science_view(job, selected=dict(job=original, science_task=task),
                                              policy={}, qualified=[])
    assert view['project']['base_root'] == ('inputs/project' if mac_child else '/project-base')
    assert task['project']['base_root'] != view['project']['base_root']
