"""W consultation retains exact A originals without granting A routing authority."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import contracts as c, controller, handoff_state, originals, shared_input_views
from test_direct_input_bindings import direct_instance, stopped_seals
from test_history_handoff import finish


@pytest.fixture
def scene(tmp_path, monkeypatch):
    root, _ = direct_instance(tmp_path)
    stopped_seals(monkeypatch)
    finish(root, 1, 'W', [], stage_intent='review', files={'observation.txt': 'Retained W observation'})
    return root


def advice(root, *, files=None, selection=None):
    requester = c.read_job(root / 'jobs/001.json')
    route = controller._route(root, 1, 'W', handoff_state.read_sealed(root, 1), requester, None, None)
    job = c.build_job(root, 2, route.role, list(route.parents), instruction=route.instruction,
        evidence_return=route.evidence_return)
    finish(root, 2, 'A', list(route.parents), files=files, selection=selection)
    (c.workspace(root, 2) / 'work/private-check.py').write_text(
        'This scratch file is not a retained scientific original')
    returned = controller._route(root, 2, 'A', handoff_state.read_sealed(root, 2), job,
        route.current_h, route.current_w)
    return c.build_job(root, 3, returned.role, list(returned.parents), instruction=returned.instruction,
        evidence_return=returned.evidence_return)


def assert_original(root, job, step):
    work = c.workspace(root, job['step'])
    path = f'inputs/parents/{step:03d}/conclusion.json'
    bound = next(row for row in job['direct_refs'] if row['path'] == path)
    actual = originals.resolve_root_ref(root, dict(bound, path=str(work / path)))
    expected = c._execution_raw(root, step)
    assert actual == expected
    argv = shared_input_views.mount_arguments(root, job, work, include_skills=False)
    assert any(argv[index:index + 3] == ['--ro-bind', str(expected), str(work / path)]
        for index in range(len(argv) - 2))
    assert not (work / path).exists()


def test_advice_returns_exact_requester_and_assessment_originals(scene):
    job = advice(scene)
    assert [ref['path'] for ref in job['direct_refs']] == [
        'inputs/parents/001/conclusion.json', 'inputs/parents/002/conclusion.json']
    assert job['worker_continuation']['requester_step'] == 1
    assert job['worker_continuation']['advice_step'] == 2
    assert_original(scene, job, 1)
    assert_original(scene, job, 2)
    assert not job.get('execution_qualifications')
    paths = [scene / 'jobs/003.json', c.workspace(scene, 3) / 'science-task.json']
    frozen = [path.read_bytes() for path in paths]
    assert c.build_job(scene, 3, 'W', [1, 2], instruction=job['instruction']) == job
    assert [path.read_bytes() for path in paths] == frozen


def test_advice_declared_artifacts_are_reusable_but_work_scratch_is_not(scene):
    job = advice(scene, files={'check.py': 'print(42)\n', 'report.txt': 'A declared check result'},
        selection=['W999-I001'])
    author = c.workspace(scene, 2)
    scratch = author / 'work/private-check.py'
    materials = {row['path']: row for row in job['direct_materials']}
    declared = {'inputs/parents/002/artifacts/check.py', 'inputs/parents/002/artifacts/report.txt'}
    assert materials.keys() == declared | {'inputs/parents/001/artifacts/observation.txt'}
    assert_original(scene, job, 2)
    c._validate_inputs(scene, c.workspace(scene, 3), job)
    argv = shared_input_views.mount_arguments(scene, job, c.workspace(scene, 3), include_skills=False)
    for path in declared:
        actual = originals.material_path(scene, materials[path])
        assert actual == author / 'artifacts' / Path(path).name
        assert actual.stat().st_mode & 0o777 == 0o400
    published = ['--ro-bind', str(author / 'artifacts'), str(c.workspace(scene, 3) / 'inputs/parents/002/artifacts')]
    assert any(argv[index:index + 3] == published for index in range(len(argv) - 2))
    assert str(scratch) not in argv and str(author / 'work') not in argv
    # Advice cannot choose an implementation for W; W can explicitly select it.
    assert job.get('selected_inputs', []) == []
    finish(scene, 3, 'W', [1, 2], stage_intent='handoff', selection=['A002-I001'])
    successor = c.build_job(scene, 4, 'W', [3])
    assert originals.material_path(scene, successor['selected_inputs'][0]['material']) == author / 'artifacts/check.py'
    assert [row['material']['path'] for row in successor['selected_inputs']] == [
        'inputs/parents/002/artifacts/check.py']


@pytest.mark.parametrize('field,value', [
    ('purpose', 'closeout'), ('final_report', {'source_cutoff': 2}), ('final_only', True),
    ('formal_review', {'subject': 2}), ('author_correction', {'root': 3}),
    ('correction_request', {'source': 3}), ('fork_source', {'step': 2}),
])
def test_special_assessments_keep_their_original_contract(field, value):
    job = dict(role='A', step=3, **{field: value})
    assert c._assessment_handoff(job, sources={}, members={}, policy=None) is None


def test_changed_consultation_source_and_public_view_are_rejected(scene):
    job = advice(scene)
    work = c.workspace(scene, 3)
    changed = c.read(work / 'science-task.json')
    changed['parents'][0]['conclusion'] = 'inputs/parents/999/conclusion.json'
    c.write(work / 'science-task.json', changed)
    with pytest.raises(ValueError):
        c._validate_task_view(scene, work, job)
    c.write(work / 'science-task.json', c.science_view(job, scene))
    job['direct_refs'][1]['path'] = 'inputs/parents/001/conclusion.json'
    with pytest.raises(ValueError):
        c._validate_inputs(scene, work, job)


def test_changed_advice_declared_material_is_rejected(scene):
    job = advice(scene, files={'check.py': 'print(42)\n'})
    original = c.workspace(scene, 2) / 'artifacts/check.py'
    original.chmod(0o600)
    original.write_text('print(43)\n')
    with pytest.raises(ValueError, match='changed|identity|original'):
        shared_input_views.mount_arguments(scene, job, c.workspace(scene, 3), include_skills=False)


def test_selected_fork_retains_advice_declared_originals(scene):
    from scidiscovery.research_loop import fork_runtime, fork_service

    source_job = advice(scene, files={'check.py': 'print(42)\n', 'report.txt': 'Retained check'})
    author = c.workspace(scene, 2)
    scratch = author / 'work/private-check.py'
    finish(scene, 3, 'W', [1, 2], stage_intent='handoff')
    for step in (1, 2, 3):
        (c.host_record(c.workspace(scene, step)) / 'runner.lock').touch(exist_ok=True)
    with controller._writer(scene):
        pass
    child = scene.parent / 'fork-child'
    limits = dict(max_tokens=1000, max_seconds=30, max_steps=1)
    preview = fork_service.preview(scene, 3, child, budget=limits)
    fork_service.create(scene, 3, child, budget=limits, expected_preview_id=preview['preview_id'],
        operation_id='assessment-declared-originals')
    selected = fork_runtime.build_selected_job(child, 3)
    assert selected['direct_materials'] == source_job['direct_materials']
    argv = shared_input_views.mount_arguments(child, selected, c.workspace(child, 3), include_skills=False)
    for material in selected['direct_materials']:
        actual = originals.material_path(child, material)
        assert any(argv[index:index + 3] == ['--ro-bind', str(actual), str(c.workspace(child, 3) / material['path'])]
            for index in range(len(argv) - 2))
    assert str(scratch) not in argv and str(author / 'work') not in argv
    assert not selected.get('execution_qualifications')
    c._validate_inputs(child, c.workspace(child, 3), selected)


def reassessment_facts(*, version=2, linked=True):
    """Frozen A2 -> W3 -> A4, with no inferred scientific candidate identity."""
    sources, members = {}, {}
    for step, role, parents in ((1, 'W', []), (2, 'A', [1]), (3, 'W', [1, 2])):
        job = dict(step=step, role=role, research_strategy_version=3,
            direct_refs=[dict(path=f'inputs/parents/{parent:03d}/conclusion.json') for parent in parents],
            evidence_return=(dict(kind='delivery_review', step=1, corrections_used=0) if step == 2 else None))
        payload = (dict(next_action='resume_research', scientific_result='A concrete retained finding.',
            limitations=['Source-derived concern; no new A experiment.'], decision_request=dict(decision='mechanism',
                question='Does the repair resolve the concrete gap?', change_criterion='Retain a decisive independent control.'))
            if step == 2 else dict(stage_intent='decision'))
        sources[step] = dict(job=job, payload=payload, seal_ref={'path': f'seal-{step}'}, seal={})
        members[step] = dict(seal_ref=sources[step]['seal_ref'],
            navigation={'path': f'nodes/goal/{step:03d}/index.json'})
    if not linked:
        sources[3]['job']['direct_refs'] = [dict(path='inputs/parents/001/conclusion.json')]
    job = dict(step=4, role='A', instruction='Independent delivery assessment', research_strategy_version=3,
        evidence_return=dict(kind='delivery_review', step=3, corrections_used=0),
        direct_refs=[dict(path='inputs/parents/003/conclusion.json')],
        history={'view': {'indexes': {'candidates': 'inputs/history/nodes/goal/003/index.json'}}})
    if version is not None:
        job['assessment_handoff_version'] = version
    return job, sources, members


def nominated_observation(facts, *, metric, size, parent=None, duplicate=False):
    step = facts['job']['step']
    call = f'call{step}'
    identity = f'local-{step:03d}-{call}-001'
    nomination = dict(mechanism_ref='mechanism.exact', candidate=identity)
    payload = dict(facts['payload'], candidate_nominations=dict(
        representatives=[nomination] * (2 if duplicate else 1), extras=[]))
    facts['payload'] = payload
    facts['control'] = (facts['job'], payload, facts['seal'], facts['seal_ref'])
    declaration = dict(artifact='artifacts/candidate.tar')
    candidate = dict(id=identity, evaluation_key='error/test-v1', metric=metric, direction='minimize',
        evidence=[dict(name='candidate.tar', size_bytes=size, snapshot='/private/never-show')])
    facts['assessment_observation'] = dict(candidates=[candidate], managed_calls=[dict(call_id=call,
        scope=dict(step=step), execution=dict(result=dict(candidates=[declaration])))], contexts=(
            [dict(candidate_id=identity, status='known_success',
                parent=dict(status='declared', candidate_id=parent, source='sealed'))] if parent else []))
    return identity


def test_reassessment_keeps_prior_request_without_candidate_correspondence():
    job, sources, members = reassessment_facts()
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    reassessment = handoff['reassessment']
    assert reassessment['previous_a']['decision_request'] == sources[2]['payload']['decision_request']
    assert reassessment['previous_a']['original'] == 'inputs/history/nodes/goal/002/science.json'
    assert reassessment['comparison']['status'] == 'unknown'
    assert reassessment['comparison']['current_candidates'] == job['history']['view']['indexes']['candidates']
    assert 'not independent assessment proof' in reassessment['interpretation']
    assert 'previous_a' not in handoff  # No raw original or old declared artifacts are added.
    assert c._assessment_original(handoff, sources=sources) is None


@pytest.mark.parametrize('missing_steps,expected_loads', [((3,), [3]), ((1, 2, 3), [2, 1, 3])])
def test_load_reassessment_acquires_each_missing_payload_through_its_step(
        tmp_path, monkeypatch, missing_steps, expected_loads):
    job, sources, members = reassessment_facts()
    expected = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    payloads = {step: sources[step].pop('payload') for step in missing_steps}
    loaded = []
    head = object()

    def source_facts(root, facts, *, head, resolve_choices):
        assert root == tmp_path
        assert head is expected_head
        assert resolve_choices is False
        step = facts['job']['step']
        assert step not in loaded
        loaded.append(step)
        facts['payload'] = payloads[step]

    expected_head = head
    monkeypatch.setattr(handoff_state, 'source_facts_from_sealed', source_facts)
    handoff = c._load_assessment_handoff(tmp_path, job, base=None, head=head,
        sources=sources, members=members, policy=None)
    assert loaded == expected_loads
    assert handoff == expected
    assert handoff['reassessment']['comparison']['status'] == 'unknown'


def test_retained_handoff_without_new_private_version_keeps_exact_old_view():
    job, sources, members = reassessment_facts(version=None)
    assert c._assessment_handoff(job, sources=sources, members=members, policy=None) == {
        'current_w': 'inputs/parents/003/conclusion.json'}


def test_reassessment_requires_frozen_direct_return_and_matching_seal():
    job, sources, members = reassessment_facts(linked=False)
    assert 'reassessment' not in c._assessment_handoff(job, sources=sources, members=members, policy=None)
    sources[3]['job']['direct_refs'].append(dict(path='inputs/parents/002/conclusion.json'))
    members[2]['seal_ref'] = {'path': 'another-seal'}
    with pytest.raises(ValueError, match='exact frozen history'):
        c._assessment_handoff(job, sources=sources, members=members, policy=None)


def test_matching_nomination_and_filename_alone_do_not_claim_changes():
    job, sources, members = reassessment_facts()
    nominated_observation(sources[1], metric=1, size=100)
    nominated_observation(sources[3], metric=0, size=200)
    comparison = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']['comparison']
    assert comparison['status'] == 'unknown'
    assert 'candidates' not in comparison


def test_exact_nominated_parent_populates_metric_and_actual_artifact_changes():
    job, sources, members = reassessment_facts()
    parent = nominated_observation(sources[1], metric=1, size=100)
    nominated_observation(sources[3], metric=0, size=200, parent=parent)
    comparison = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']['comparison']
    assert comparison['status'] == 'available'
    row, = comparison['candidates']
    assert row['previous_candidate'] == 'W001-C001/artifacts/candidate.tar'
    assert row['current_candidate'] == 'W003-C001/artifacts/candidate.tar'
    assert row['changed_metric'] == dict(evaluation_key='error/test-v1', direction='minimize', previous=1, current=0)
    assert row['changed_artifact']['previous_size_bytes'] == 100
    assert row['changed_artifact']['current_size_bytes'] == 200
    assert '/private/' not in str(comparison)
    assert 'local-' not in str(comparison)


@pytest.mark.parametrize('ambiguity', ['nomination', 'parent', 'candidate'])
def test_ambiguous_comparison_remains_unknown(ambiguity):
    job, sources, members = reassessment_facts()
    parent = nominated_observation(sources[1], metric=1, size=100)
    nominated_observation(sources[3], metric=0, size=200, parent=parent, duplicate=ambiguity == 'nomination')
    observed = sources[3]['assessment_observation']
    if ambiguity == 'parent':
        observed['contexts'] *= 2
    if ambiguity == 'candidate':
        observed['candidates'] *= 2
    assert c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']['comparison']['status'] == 'unknown'


def test_equal_artifact_size_and_different_measurement_identity_remain_unknown():
    job, sources, members = reassessment_facts()
    parent = nominated_observation(sources[1], metric=1, size=100)
    nominated_observation(sources[3], metric=0, size=100, parent=parent)
    sources[3]['assessment_observation']['candidates'][0]['evaluation_key'] = 'another-test'
    row, = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']['comparison']['candidates']
    assert row['artifact_status'] == row['metrics_status'] == 'unknown'
    assert 'changed_metric' not in row and 'changed_artifact' not in row


def test_reassessment_feedback_is_bounded_with_full_public_read_path():
    job, sources, members = reassessment_facts()
    payload = sources[2]['payload']
    payload['scientific_result'] = 'A' * 10_000
    payload['decision_request']['question'] = 'Q' * 10_000
    payload['decision_request']['change_criterion'] = 'C' * 10_000
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    previous = handoff['reassessment']['previous_a']
    assert previous['scientific_result_truncated']
    assert previous['decision_request']['question_truncated']
    assert previous['decision_request']['change_criterion_truncated']
    assert len(str(handoff).encode()) < 4000
    assert previous['original'].endswith('/002/science.json')


def authored_material(step, path, size, **extra):
    return dict(path=f'inputs/parents/{step:03d}/artifacts/{path}',
        source=f'/private/originals/{step:03d}/artifacts/{path}', size_bytes=size,
        file_stat={'private': 'accepted by producer'}, **extra)


def test_reassessment_without_nominations_shows_exact_authored_repair_changes(monkeypatch):
    job, sources, members = reassessment_facts()
    sources[1]['seal']['materials'] = [
        authored_material(1, 'candidate/sparse_equilibrium.py', 13902),
        authored_material(1, 'package.json', 689)]
    sources[3]['seal']['materials'] = [
        authored_material(3, 'candidate/sparse_equilibrium.py', 16542),
        authored_material(3, 'package.json', 688)]
    def unexpected_read(*args, **kwargs):
        raise AssertionError('Comparison must use already accepted seal materials')
    monkeypatch.setattr(c, 'read', unexpected_read)
    monkeypatch.setattr(c, 'regular', unexpected_read)
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    reassessment = handoff['reassessment']
    assert reassessment['comparison']['status'] == 'unknown'
    changes = reassessment['authored_changes']
    assert changes['previous_w'] == dict(step=1, index='inputs/history/nodes/goal/001/index.json')
    assert changes['current_w'] == dict(step=3, index='inputs/history/nodes/goal/003/index.json')
    assert changes['files'][0] == dict(path='artifacts/candidate/sparse_equilibrium.py',
        basis='different_sealed_sizes', previous_size_bytes=13902, current_size_bytes=16542)
    assert 'candidate identity or scientific improvement' in changes['interpretation']
    assert '/private/' not in str(changes) and 'file_stat' not in str(changes)
    assert 'sha256' not in str(changes)


def test_authored_changes_exclude_other_producers_logs_history_and_ambiguous_paths():
    _, sources, members = reassessment_facts()
    excluded = ['retained-experiments/result.json', 'experiments/result.json',
        'execution-logs/run.txt', 'logs/run.txt', 'control/state.json',
        'history/candidate.py', 'retained/candidate.py', 'run.log',
        'stdout.txt', '.git/config', '../outside.py', 'nested//invalid.py']
    for step in (1, 3):
        rows = [authored_material(step, path, step) for path in excluded]
        rows += [authored_material(99, 'foreign.py', step),
            authored_material(step, 'duplicate.py', step),
            authored_material(step, 'duplicate.py', step + 1),
            authored_material(step, 'equal.py', 100)]
        sources[step]['seal']['materials'] = rows
    assert c._assessment_authored_changes(sources[1], sources[3], members=members) is None
    job, _, _ = reassessment_facts()
    assert 'authored_changes' not in c._assessment_handoff(
        job, sources=sources, members=members, policy=None)['reassessment']


def test_authored_changes_equal_sizes_remain_unknown_without_a_hash_contract():
    _, sources, members = reassessment_facts()
    sources[1]['seal']['materials'] = [authored_material(1, 'model.bin', 100, sha256='a' * 64),
        authored_material(1, 'unknown.bin', 100, sha256='invalid')]
    sources[3]['seal']['materials'] = [authored_material(3, 'model.bin', 100, sha256='b' * 64),
        authored_material(3, 'unknown.bin', 100, sha256='c' * 64)]
    assert c._assessment_authored_changes(sources[1], sources[3], members=members) is None


def test_authored_changes_keep_generic_scientific_paths_eligible():
    _, sources, members = reassessment_facts()
    for step in (1, 3):
        sources[step]['seal']['materials'] = [authored_material(step, path, step)
            for path in ('inputs/conditions.json', 'trajectory.jsonl', 'custom.model')]
    changes = c._assessment_authored_changes(sources[1], sources[3], members=members)
    assert {row['path'] for row in changes['files']} == {
        'artifacts/inputs/conditions.json', 'artifacts/trajectory.jsonl', 'artifacts/custom.model'}


def test_authored_changes_are_bounded_and_deterministic():
    _, sources, members = reassessment_facts()
    names = ['000-package.json', *[f'candidate/model-{index}.py' for index in range(8)]]
    for step in (1, 3):
        sources[step]['seal']['materials'] = [authored_material(step, path, step) for path in reversed(names)]
    changes = c._assessment_authored_changes(sources[1], sources[3], members=members)
    assert [row['path'] for row in changes['files']] == [
        'artifacts/000-package.json', 'artifacts/candidate/model-0.py', 'artifacts/candidate/model-1.py']
    assert changes['omitted_count'] == 6
    import json
    assert len(json.dumps(changes, ensure_ascii=False).encode()) <= 1536
    for step in (1, 3):
        sources[step]['seal']['materials'].reverse()
    assert c._assessment_authored_changes(sources[1], sources[3], members=members) == changes


def _multi_round_reassessment_facts(*, rounds=2, version=3):
    """Build W1 -> A2 -> W3 -> A4 -> ... -> W(2r+1) -> A(2r+2) delivery-review chain."""
    sources, members = {}, {}
    total_w_a = rounds * 2 + 1
    for step in range(1, total_w_a + 1):
        is_w = (step % 2 == 1)
        role = 'W' if is_w else 'A'
        if step == 1:
            parents = []
        elif is_w:
            parents = [step - 2, step - 1]
        else:
            parents = [step - 1]
        job = dict(step=step, role=role, research_strategy_version=3,
            direct_refs=[dict(path=f'inputs/parents/{parent:03d}/conclusion.json') for parent in parents],
            evidence_return=(dict(kind='delivery_review', step=step - 1, corrections_used=0) if not is_w else None))
        payload = (dict(next_action='resume_research',
            summary=f'Round {step // 2} summary',
            scientific_result=f'Round {step // 2} concrete finding.',
            limitations=[f'Round {step // 2} limitation.'],
            decision_request=dict(decision='mechanism',
                question=f'Round {step // 2} question?',
                change_criterion=f'Round {step // 2} criterion.'))
            if not is_w else dict(stage_intent='decision'))
        sources[step] = dict(job=job, payload=payload, seal_ref={'path': f'seal-{step}'}, seal={})
        members[step] = dict(seal_ref=sources[step]['seal_ref'],
            navigation={'path': f'nodes/goal/{step:03d}/index.json'})
    final_step = total_w_a + 1
    job = dict(step=final_step, role='A', instruction='Independent delivery assessment', research_strategy_version=3,
        evidence_return=dict(kind='delivery_review', step=total_w_a, corrections_used=0),
        direct_refs=[dict(path=f'inputs/parents/{total_w_a:03d}/conclusion.json')],
        history={'view': {'indexes': {'candidates': f'inputs/history/nodes/goal/{total_w_a:03d}/index.json'}}})
    if version is not None:
        job['assessment_handoff_version'] = version
    return job, sources, members


def test_v3_reassessment_includes_prior_assessments_trail_and_preserves_v2():
    # Single-round A2 -> W3 -> A4 has no earlier A before previous_a, so prior_assessments is omitted.
    job_single, sources_single, members_single = reassessment_facts(version=3)
    single = c._assessment_handoff(job_single, sources=sources_single, members=members_single, policy=None)
    assert 'prior_assessments' not in single['reassessment']

    # Multi-round A2 -> W3 -> A4 -> W5 -> A6 exposes A2 in prior_assessments for v3, not v2.
    job_v3, sources, members = _multi_round_reassessment_facts(rounds=2, version=3)
    handoff_v3 = c._assessment_handoff(job_v3, sources=sources, members=members, policy=None)
    reassessment = handoff_v3['reassessment']
    assert reassessment['previous_a']['step'] == 4
    assert reassessment['prior_assessments'] == [dict(
        step=2,
        original='inputs/history/nodes/goal/002/science.json',
        next_action='resume_research',
        decision='mechanism',
        question='Round 1 question?',
        summary='Round 1 summary',
    )]
    assert reassessment['prior_assessments_omitted_count'] == 0

    job_v2 = dict(job_v3, assessment_handoff_version=2)
    handoff_v2 = c._assessment_handoff(job_v2, sources=sources, members=members, policy=None)
    assert 'prior_assessments' not in handoff_v2['reassessment']
    assert 'prior_assessments_omitted_count' not in handoff_v2['reassessment']


def test_v3_load_reassessment_lazily_acquires_earlier_prior_assessment_steps(tmp_path, monkeypatch):
    job, sources, members = _multi_round_reassessment_facts(rounds=2, version=3)
    expected = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    payloads = {step: sources[step].pop('payload') for step in (1, 2, 3, 4, 5)}
    loaded = []
    head = object()

    def source_facts(root, facts, *, head, resolve_choices):
        assert root == tmp_path and resolve_choices is False
        step = facts['job']['step']
        assert step not in loaded
        loaded.append(step)
        facts['payload'] = payloads[step]

    monkeypatch.setattr(handoff_state, 'source_facts_from_sealed', source_facts)
    handoff = c._load_assessment_handoff(tmp_path, job, base=None, head=head,
        sources=sources, members=members, policy=None)
    assert handoff == expected
    assert set(loaded) == {1, 2, 3, 4, 5}


def test_v3_prior_assessments_respects_count_and_byte_bounds():
    import json
    job, sources, members = _multi_round_reassessment_facts(rounds=9, version=3)
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy=None)
    prior = handoff['reassessment']['prior_assessments']
    omitted = handoff['reassessment']['prior_assessments_omitted_count']
    assert 1 <= len(prior) <= c.MAX_PRIOR_ASSESSMENTS
    assert len(prior) + omitted == 8
    assert omitted >= 2
    assert len(json.dumps(prior, ensure_ascii=False).encode()) <= c.MAX_PRIOR_ASSESSMENTS_BYTES
    # Most recent earlier A appears first.
    assert [row['step'] for row in prior] == sorted((row['step'] for row in prior), reverse=True)


@pytest.mark.parametrize('rounds', [9, 33])
def test_v3_prior_assessments_reports_exact_omissions_at_known_chain_head(rounds):
    job, sources, members = _multi_round_reassessment_facts(rounds=rounds)
    reassessment = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']
    assert len(reassessment['prior_assessments']) + reassessment['prior_assessments_omitted_count'] == rounds - 1
    assert 'prior_assessments_omitted_count_is_lower_bound' not in reassessment


def test_v3_forty_prior_reviews_marks_capped_omissions_as_lower_bound(monkeypatch):
    job, sources, members = _multi_round_reassessment_facts(rounds=40)
    # The 32 retained traversal results end at A16/W15. Counting beyond that
    # cap must not acquire A14, even when its original is not already loaded.
    del sources[14], members[14]

    def unexpected_read(*args, **kwargs):
        raise AssertionError('Bounded assessment projection must use accepted facts only')

    monkeypatch.setattr(c, 'read', unexpected_read)
    monkeypatch.setattr(c, 'regular', unexpected_read)
    reassessment = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']
    assert reassessment['previous_a']['step'] == 80
    assert reassessment['prior_assessments_omitted_count_is_lower_bound'] is True
    assert len(reassessment['prior_assessments']) + reassessment['prior_assessments_omitted_count'] == 32
    assert reassessment['prior_assessments_omitted_count'] < 39 - len(reassessment['prior_assessments'])


def test_v3_prior_assessments_marks_worker_hop_cap_as_lower_bound():
    job, sources, members = _multi_round_reassessment_facts()
    for step in range(4, 23):
        role = 'A' if step == 21 else 'W'
        parents = [20, 21] if step == 22 else [step - 1]
        prior = dict(step=step, role=role, research_strategy_version=3,
            direct_refs=[dict(path=f'inputs/parents/{parent:03d}/conclusion.json') for parent in parents],
            evidence_return=(dict(kind='delivery_review', step=20, corrections_used=0) if role == 'A' else None))
        sources[step] = dict(job=prior,
            payload=sources[2]['payload'] if role == 'A' else dict(stage_intent='decision'),
            seal_ref={'path': f'seal-{step}'}, seal={})
        members[step] = dict(seal_ref=sources[step]['seal_ref'],
            navigation={'path': f'nodes/goal/{step:03d}/index.json'})
    job.update(step=23, direct_refs=[dict(path='inputs/parents/022/conclusion.json')],
        evidence_return=dict(kind='delivery_review', step=22, corrections_used=0))
    del sources[3], members[3]  # Beyond the W20 -> W4 traversal cap.
    reassessment = c._assessment_handoff(job, sources=sources, members=members, policy=None)['reassessment']
    assert reassessment['previous_a']['step'] == 21
    assert reassessment['prior_assessments'] == []
    assert reassessment['prior_assessments_omitted_count'] == 0
    assert reassessment['prior_assessments_omitted_count_is_lower_bound'] is True


def test_new_delivery_review_job_stamps_assessment_handoff_version_5(tmp_path, monkeypatch):
    root, _ = direct_instance(tmp_path)
    stopped_seals(monkeypatch)
    finish(root, 1, 'W', [], stage_intent='decision')
    job = c.build_job(root, 2, 'A', [1], evidence_return=dict(kind='delivery_review', step=1, corrections_used=0))
    assert job['assessment_handoff_version'] == 5
