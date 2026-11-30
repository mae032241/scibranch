"""Ordinary closeout diagnostics never authorize a replacement native task."""
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import accepted_budget, budget, contracts, controller
from scidiscovery.research_loop import correction, engineering, fork_runtime

_native_call = controller._native_call


@pytest.fixture
def closeout(tmp_path, monkeypatch):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Preserve the same original closeout task during recovery.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=100., max_steps=3, model='fixture',
        reasoning_effort='high', search_policy=None)
    sources = dict(items=[], omitted_count=0, source_nodes=[])
    begin = budget.begin_closeout(root, 0, 1, 'scientific_deliver', delivery_sources=sources)
    contracts.build_job(root, 1, 'A', [], purpose='closeout', source_cutoff=0, delivery_sources=sources)
    record = root / 'native-evidence/001'
    contracts.write(record / 'native-intent.json', dict(step=1))
    outcome = dict(returncode=1)
    contracts.write(record / 'native-outcome.json', outcome)
    calls = []
    monkeypatch.setattr(budget, 'closeout_state', lambda root: dict(begin=begin))
    monkeypatch.setattr(budget, 'final_a_barrier', lambda root: None)
    monkeypatch.setattr(budget, 'scientific_steps', lambda root, before: [])
    monkeypatch.setattr(budget, 'historical_step_limit', lambda root: 1)
    monkeypatch.setattr(budget, 'task_step_available', lambda root, step: True)
    monkeypatch.setattr(budget, 'execution_blocked', lambda root: False)
    monkeypatch.setattr(budget, 'transition', lambda *args: None)
    monkeypatch.setattr(correction, 'gate', lambda root, step: None)
    monkeypatch.setattr(fork_runtime, 'bootstrap', lambda root: None)
    monkeypatch.setattr(fork_runtime, 'is_fork', lambda root: False)
    monkeypatch.setattr(controller.execution, 'record', lambda root, step: record)
    monkeypatch.setattr(controller.runtime, 'node_state', lambda root, step: 'terminal')
    monkeypatch.setattr(controller, '_closeout_funds', lambda *args, **kwargs: True)
    monkeypatch.setattr(engineering, 'sources', lambda root, step: sources)
    monkeypatch.setattr(contracts, 'build_job', lambda *args, **kwargs: None)
    monkeypatch.setattr(controller, '_closeout_result', lambda root, status, **details: dict(status=status, **details))
    monkeypatch.setattr(controller, '_native_call', lambda *args, **kwargs: calls.append((args, kwargs)))
    return SimpleNamespace(root=root, record=record, outcome=outcome, begin=begin, calls=calls)


def test_running_original_is_collected_through_existing_output_repair_route(closeout, monkeypatch):
    monkeypatch.setattr(controller.runtime, 'node_state', lambda root, step: 'running')

    def collect(*args, **kwargs):
        closeout.calls.append((args, kwargs))
        raise controller.OutputRepairRequired('missing_output', 'Return the required scientific JSON')

    monkeypatch.setattr(controller, '_native_call', collect)
    result = controller._run_closeout(closeout.root)
    assert result == dict(status='output_repair_required', step=1, reason='missing_output')
    assert closeout.calls == [((closeout.root, 1), {})]


@pytest.mark.parametrize('launch', [False, True])
@pytest.mark.parametrize('repair_context', [False, True])
def test_resume_unavailable_only_means_output_repair_in_explicit_repair_context(closeout, monkeypatch, repair_context, launch):
    contracts.write(closeout.record / 'native-outcome.json', dict(returncode=0))
    if launch:
        (closeout.record / 'native-intent.json').unlink()
    error = controller.continuation.ResumeUnavailable(
        'worker_resume_limit' if repair_context else 'worker_fragment_checkpoint_unavailable')
    if repair_context:
        error.status = 'output_repair_unavailable'

    def unavailable(*args, **kwargs):
        closeout.calls.append((args, kwargs))
        raise error

    monkeypatch.setattr(controller, '_native_call', unavailable)
    result = controller._run_closeout(closeout.root)
    assert result['status'] == ('output_repair_unavailable' if repair_context else 'closeout_native_unsealed')
    assert result['reason'] == str(error) and result['step'] == 1
    assert len(closeout.calls) == 1 and closeout.calls[0][1] == (dict(launch=True) if launch else {})
    assert not (closeout.record / 'continuations').exists()


@pytest.mark.parametrize('launch', [False, True])
def test_original_integrity_value_error_is_not_relabelled_as_closeout_failure(closeout, monkeypatch, launch):
    contracts.write(closeout.record / 'native-outcome.json', dict(returncode=0))
    if launch:
        (closeout.record / 'native-intent.json').unlink()
    error = ValueError('Original process receipt binding changed')

    def invalid(*args, **kwargs):
        raise error

    monkeypatch.setattr(controller, '_native_call', invalid)
    with pytest.raises(ValueError) as caught:
        controller._run_closeout(closeout.root)
    assert caught.value is error


@pytest.mark.parametrize('damage', ['missing', 'changed'])
def test_initial_attempt_raw_integrity_failure_is_rejected_by_inventory(tmp_path, monkeypatch, damage):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Retain this exact original scientific output.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=100., max_steps=3, model='fixture',
        reasoning_effort='high', search_policy=None)
    job = contracts.build_job(root, 1, 'A', [])
    record = root / 'native-evidence/001'
    accepted_budget.accept_native(root, 1, record, dict(step=1,
        task_ref=contracts.record_ref(root / 'jobs/001.json')))
    raw = record / 'science-output.json'
    raw.write_text('{"fixture":"the exact original output"}\n')
    contracts.write(record / 'native-outcome.json', dict(returncode=0,
        native_started=False, cleanup='not_started', raw_ref=contracts.file_ref(raw),
        usage=dict(unknown_steps=[])))
    begin = dict(mode='model', first_step=1, source_cutoff=0,
        stop_reason='scientific_deliver', preparation_seconds=0.)
    monkeypatch.setattr(budget, 'closeout_state', lambda root: dict(begin=begin))
    monkeypatch.setattr(controller, '_terminal_success',
        lambda *args: pytest.fail('The collection gate must not inspect or suppress raw integrity errors'))
    if damage == 'missing':
        raw.unlink()
    else:
        raw.write_text('{"fixture":"a changed output with different size"}\n')
    with pytest.raises(ValueError) as caught:
        controller._run_closeout(root)
    assert not (record / 'result-identity.json').exists()
    assert not (record / 'continuations').exists()


@pytest.mark.parametrize('arbitrated', [False, True])
def test_first_launch_failure_keeps_original_resume_guidance(closeout, monkeypatch, arbitrated):
    (closeout.record / 'native-intent.json').unlink()
    (closeout.record / 'native-outcome.json').unlink()
    monkeypatch.setattr(controller, '_native_call', _native_call)

    def execute(root, step):
        closeout.calls.append((root, step))
        contracts.write(closeout.record / 'native-intent.json', dict(step=step))
        contracts.write(closeout.record / 'native-outcome.json', dict(returncode=1))
        raise RuntimeError('Private native diagnostic /private/native-home/token')

    monkeypatch.setattr(controller.native, 'execute_native', execute)
    monkeypatch.setattr(controller.continuation, 'automatic_decision', lambda root, step, *, inventory=None:
        dict(action='stop', reason='automatic_recovery_final_boundary', source_record=str(closeout.record))
        if arbitrated else dict(action='none'))
    monkeypatch.setattr(controller, '_recovery_state', lambda root, step, selected:
        (closeout.record / 'automatic-recovery.json', {}))
    result = controller._run_closeout(closeout.root)
    assert set(result) == {'status', 'step', 'reason'}
    assert {key: result[key] for key in ('status', 'step')} == dict(status='closeout_native_unsealed', step=1)
    assert closeout.calls == [(closeout.root, 1)]
    assert (closeout.record / 'automatic-recovery.json').exists() is arbitrated
    assert not (closeout.record / 'continuations').exists()


def test_final_closeout_keeps_its_separate_protected_route(closeout, monkeypatch):
    closeout.begin['mode'] = 'final'
    final_calls = []
    monkeypatch.setattr(controller, '_run_final', lambda root, begin:
        final_calls.append((root, begin)) or dict(status='protected_final'))
    assert controller._run_closeout(closeout.root) == dict(status='protected_final')
    assert final_calls == [(closeout.root, closeout.begin)] and closeout.calls == []


@pytest.mark.parametrize('launch', [False, True])
@pytest.mark.parametrize('returncode, expected_reason', [
    (1, 'Original closeout native failed; explicit worker-resume required for the same original task'),
    (0, 'Original closeout native outcome remains unsealed; reconcile the same original without replay'),
])
def test_incomplete_native_turn_error_returns_closeout_native_unsealed_from_error_outcome(
        closeout, monkeypatch, launch, returncode, expected_reason):
    contracts.write(closeout.record / 'native-outcome.json', dict(returncode=1 - returncode))
    if launch:
        (closeout.record / 'native-intent.json').unlink()
    outcome = dict(returncode=returncode, stop_reason='native_failure_event' if returncode else 'wall_limit')
    error = contracts.IncompleteNativeTurnError('Terminal scientific output is unverified or changed',
        inventory=None, record=closeout.record, outcome=outcome)

    def incomplete(*args, **kwargs):
        closeout.calls.append((args, kwargs))
        raise error

    monkeypatch.setattr(controller, '_native_call', incomplete)
    monkeypatch.setattr(controller, '_closeout_native_reason',
        lambda *args: pytest.fail('Must not reopen native-outcome.json when error.outcome is supplied'))
    result = controller._run_closeout(closeout.root)
    assert result == dict(status='closeout_native_unsealed', step=1, reason=expected_reason)
    assert len(closeout.calls) == 1 and closeout.calls[0][1] == (dict(launch=True) if launch else {})


@pytest.mark.parametrize('launch', [False, True])
def test_plain_integrity_value_error_with_same_message_still_reraises(closeout, monkeypatch, launch):
    contracts.write(closeout.record / 'native-outcome.json', dict(returncode=1))
    if launch:
        (closeout.record / 'native-intent.json').unlink()
    error = ValueError('Terminal scientific output is unverified or changed')

    def tampered(*args, **kwargs):
        raise error

    monkeypatch.setattr(controller, '_native_call', tampered)
    with pytest.raises(ValueError) as caught:
        controller._run_closeout(closeout.root)
    assert caught.value is error


@pytest.mark.parametrize('launch', [False, True])
def test_final_boundary_resume_unavailable_reuses_inventory_outcome_without_disk_read(closeout, monkeypatch, launch):
    contracts.write(closeout.record / 'native-outcome.json', dict(returncode=0))
    if launch:
        (closeout.record / 'native-intent.json').unlink()
    inventory = contracts.CurrentInventory(closeout.root, dict(step=1, role='A'), closeout.record, 0,
        [], {}, native_outcome=dict(returncode=1, stop_reason='native_failure_event'))
    error = controller._AutomaticRecoveryUnavailable('automatic_recovery_final_boundary', inventory=inventory)

    def stopped(*args, **kwargs):
        raise error

    monkeypatch.setattr(controller, '_native_call', stopped)
    monkeypatch.setattr(controller, '_closeout_native_reason',
        lambda *args: pytest.fail('Must reuse error.inventory.native_outcome without reopening native-outcome.json'))
    result = controller._run_closeout(closeout.root)
    assert set(result) == {'status', 'step', 'reason'}
    assert {key: result[key] for key in ('status', 'step')} == dict(status='closeout_native_unsealed', step=1)


@pytest.mark.parametrize('event,code,rejected,expected',[
    ('turn.failed','capacity_exceeded',False,True),
    ('error','capacity_exceeded',True,True),
    ('turn.incomplete','native_process_exit',False,False),
    ('error','connection_error',False,False),
])
def test_stopped_recovery_requires_positive_native_original(tmp_path,event,code,rejected,expected):
    from scidiscovery.research_loop import continuation, native_recovery, native_usage
    stream=tmp_path/'native.jsonl'
    stream.write_text('original bounded failure stream')
    outcome=dict(native_started=True,returncode=1,terminal_observed=False,stop_reason='native_failure_event',
        native_activity_observed=False,cleanup='observed_group_cleaned',
        native_stream=native_usage.stream_binding(stream),native_failure=native_recovery.classify(
            dict(type=event,code=code,accepted=not rejected)))
    assert continuation.known_recovery_stop(tmp_path,policy={},intent={},outcome=outcome) is expected
    outcome['technical_diagnostic']=dict(phase='turn_start',code='response_lost',
        original_call_state='unknown',thread_bound=True,turn_bound=False)
    assert not continuation.known_recovery_stop(tmp_path,policy={},intent={},outcome=outcome)


@pytest.mark.parametrize('event,code,ambiguous,expected',[
    ('turn.failed','capacity_exceeded',False,True),
    ('turn.interrupted','capacity_exceeded',False,True),
    ('turn.failed','capacity_exceeded',True,False),
    ('turn.incomplete','native_process_exit',False,False),
    ('error','connection_error',False,False),
])
def test_stopped_recovery_uses_exact_compact_failed_turn(tmp_path,event,code,ambiguous,expected):
    from scidiscovery.research_loop import backends, continuation, native_recovery, native_usage
    raw=[dict(type='error',code='connection_error'),dict(type=event,code=code)]
    stream=tmp_path/'native.jsonl'
    import json
    stream.write_text(''.join(json.dumps(row)+'\n' for row in raw))
    failures=[native_recovery.classify(row) for row in raw]
    diagnostic=native_recovery.combine(failures)
    assert diagnostic['event_type']=='error'
    evidence=dict(version=1,source='native_owner_v1',ambiguous=ambiguous,activity=False,thread='original',
        failures=backends.Codex.terminal_failure_evidence(failures))
    outcome=dict(native_started=True,returncode=1,terminal_observed=False,stop_reason='native_failure_event',
        native_activity_observed=False,cleanup='observed_group_cleaned',thread_id='original',
        native_stream=native_usage.stream_binding(stream),native_failure=diagnostic,terminal_evidence=evidence)
    assert continuation.known_recovery_stop(tmp_path,policy={},intent={},outcome=outcome) is expected
    outcome['technical_diagnostic']=dict(phase='context_report',code='turn_identity_changed',
        original_call_state='unknown',thread_bound=True,turn_bound=False)
    assert not continuation.known_recovery_stop(tmp_path,policy={},intent={},outcome=outcome)
