"""Host wait classification from retained originals; no native or backend runs."""
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import budget, continuation, contracts as c, execution, managed_wait


def waiting(tmp_path, monkeypatch, *, state, seconds):
    job = dict(step=1, role='W')
    c.write(tmp_path / 'jobs/001.json', job)
    record = tmp_path / 'native-evidence/001'
    record.mkdir(parents=True)
    accepted = tmp_path / 'original/accepted.json'
    c.write(accepted, dict(call_id='original-call'))
    observed = accepted.parent / 'execution-observation.json'
    if state in {'known_success', 'known_failed'}:
        c.write(observed, dict(status=state))
    saved = {path: path.read_bytes() for path in (tmp_path / 'jobs/001.json', accepted)}
    if observed.exists():saved[observed] = observed.read_bytes()
    config = dict(execution_interface=dict(capabilities=dict(query=True)))
    queries, wakes = [], []
    monkeypatch.setattr(execution, 'record', lambda *args: record)
    monkeypatch.setattr(managed_wait, 'validate', lambda *args: dict(calls=[dict(accepted=dict(path=str(accepted)))]))
    monkeypatch.setattr(continuation, 'validate_wake_policy', lambda *args: {})
    monkeypatch.setattr(managed_wait, '_config', lambda *args: (None, config))
    monkeypatch.setattr(managed_wait.e, 'verify_observation', lambda *args, **kwargs: None)
    def status(call):
        queries.append(call)
        return dict(state=state)
    monkeypatch.setattr(managed_wait.e, 'load', lambda *args: SimpleNamespace(status_details=status))
    monkeypatch.setattr(budget, 'snapshot', lambda *args: dict(seconds_remaining=seconds))
    monkeypatch.setattr(continuation, 'wake_start', lambda root, step, proofs: wakes.append((step, proofs)))
    monkeypatch.setattr(managed_wait.time, 'sleep', lambda *args: pytest.fail('No pending poll is expected'))
    return saved, observed, queries, wakes


@pytest.mark.parametrize('state,reason', [
    ('running', 'managed_execution_wait_deadline'),
    ('known_success', 'managed_execution_terminal_wake_deadline'),
    ('known_failed', 'managed_execution_terminal_wake_deadline'),
])
def test_expired_wait_distinguishes_pending_and_terminal(tmp_path, monkeypatch, state, reason):
    saved, _, queries, wakes = waiting(tmp_path, monkeypatch, state=state, seconds=0)
    with pytest.raises(managed_wait.ExecutionWaiting) as stopped:
        managed_wait.wait_and_wake(tmp_path, 1)
    assert stopped.value.reason == reason and wakes == []
    assert queries == ([] if state.startswith('known_') else ['original-call'])
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    assert not (tmp_path / 'native-evidence/001/continuations').exists()


def test_verified_terminal_still_uses_original_wake_admission(tmp_path, monkeypatch):
    saved, observed, queries, _ = waiting(tmp_path, monkeypatch, state='known_success', seconds=1)
    calls = []
    def refused(root, step, proofs):
        calls.append((root, step, proofs))
        raise budget.NodeBudgetUnavailable('worker_resume_budget_unavailable')
    monkeypatch.setattr(continuation, 'wake_start', refused)
    with pytest.raises(budget.NodeBudgetUnavailable, match='worker_resume_budget_unavailable'):
        managed_wait.wait_and_wake(tmp_path, 1)
    assert calls == [(tmp_path, 1, [managed_wait.e.proof(observed)])] and queries == []
    assert all(path.read_bytes() == raw for path, raw in saved.items())


@pytest.mark.parametrize('status,reason', [
    ('budget_exhausted', 'shared_time_exhausted'),
    ('budget_exhausted', 'shared_budget_exhausted'),
    ('budget_unavailable', 'shared_usage_unknown'),
])
def test_budget_refusal_handoff_finishes_scientific_response_without_wait(monkeypatch, status, reason):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Refusal must not query an original'))
    result = managed_wait.handoff({}, dict(status=status, accepted=False, reason=reason), 'run')
    assert result['action'] == 'finalize_response' and result['reason'] == reason
    assert 'normal scientific JSON' in result['instruction']
    assert 'not performed' in result['instruction'] and 'Preserve existing code' in result['instruction']
    assert 'review requests and polling' in result['instruction']
    assert 'call_id' not in result and 'poll_interval_seconds' not in result
    if status == 'budget_unavailable':
        assert 'Shared usage remains unknown' in result['instruction']
        assert 'do not report zero usage' in result['instruction']


@pytest.mark.parametrize('accepted', [None, True])
def test_budget_words_without_proven_nonacceptance_do_not_finish_original(accepted):
    result = managed_wait.handoff(None, dict(status='budget_exhausted', accepted=accepted,
        reason='shared_time_exhausted', call_id='original-call'), 'query')
    assert result['action'] == 'reconcile_or_stop'


def test_caller_error_with_proven_nonacceptance_corrects_request_without_original(monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Rejected request has no original to query'))
    result = managed_wait.handoff(None, dict(status='caller_error', accepted=False,
        error='invalid_arguments', note='Remove unsupported --change-intent.'), 'run')
    assert result['action'] == 'correct_request' and result['reason'] == 'execution_not_accepted'
    assert 'This request was not accepted' in result['instruction']
    assert 'no original call from this request to look up' in result['instruction']
    assert 'Correct the reported arguments or inputs, then submit the corrected request' in result['instruction']
    assert 'separately accepted original call' in result['instruction'] and 'never resubmit it' in result['instruction']
    assert 'call_id' not in result and 'poll_interval_seconds' not in result


@pytest.mark.parametrize('accepted', [None, True])
def test_caller_error_without_proven_nonacceptance_preserves_original(accepted, monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Unavailable response must preserve the original'))
    result = managed_wait.handoff({}, dict(status='caller_error', accepted=accepted,
        error='invalid_arguments', note='Remove unsupported --change-intent.', call_id='original-call'), 'run')
    assert result['action'] == 'reconcile_or_stop'
    assert result['reason'] == 'original_response_unavailable' and result['call_id'] == 'original-call'


@pytest.mark.parametrize('status', ['unknown', 'integrity_error', 'unresolved'])
def test_caller_error_words_do_not_authorize_corrected_execution(status, monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Missing configuration must preserve uncertainty'))
    result = managed_wait.handoff(None, dict(status=status, accepted=False, error='caller_error',
        note='This request was not accepted; remove unsupported --change-intent.', call_id='original-call'), 'run')
    assert result['action'] == 'reconcile_or_stop'
    assert 'never' in result['instruction'].lower() or 'preserve' in result['instruction'].lower()


@pytest.mark.parametrize('reason', ['worker_context_review_due','worker_context_observation_unknown'])
def test_context_refusal_requests_handoff_without_inventing_review_question(reason, monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Rejected request has no original to query'))
    result=managed_wait.handoff({},dict(status='review_required',accepted=False,reason=reason),'run')
    assert result['action']=='finalize_response' and result['reason']==reason
    assert 'stage_intent=handoff' in result['instruction']
    assert 'research_memory' in result['instruction']
    assert 'unknown observation alone does not prevent handoff' in result['instruction']
    assert 'stage_intent=review' not in result['instruction']
    assert 'call_id' not in result and 'poll_interval_seconds' not in result


def test_progress_refusal_uses_existing_reflection_route_without_fabricating_question(monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Rejected request has no original to query'))
    result=managed_wait.handoff({},dict(status='review_required',accepted=False,
        reason='worker_progress_review_due'),'run')
    assert 'stage_intent=continue' in result['instruction']
    assert 'own concrete, nonblank consultation_question' in result['instruction']
    assert 'do not invent one' in result['instruction']
    assert 'separately accepted original calls' in result['instruction']


def test_nonwake_pending_hint_spaces_same_call_queries_without_extending_deadline(monkeypatch):
    config=dict(execution_interface=dict(capabilities=dict(query=True)))
    monkeypatch.setattr(managed_wait.e,'Records',lambda *args:SimpleNamespace(
        accepted=lambda call:None,external=lambda call:'original-external-run'))
    monkeypatch.setattr(managed_wait.e,'original_configuration',lambda *args:config)
    monkeypatch.setattr(managed_wait.e,'_retained_observation',lambda *args:None)
    monkeypatch.setattr(managed_wait.experiment_client,'root_for_configuration',lambda *args,**kwargs:None)
    result=managed_wait.handoff(config,dict(status='running',call_id='original-call'),'query')
    assert result['action']=='poll_original' and result['call_id']=='original-call'
    assert result['poll_interval_seconds']==10
    assert 'space queries farther apart' in result['instruction']
    assert 'original finite external-call deadline' in result['instruction']
    assert 'never rerun or resubmit this call' in result['instruction']
    assert managed_wait.POLL_SECONDS==1


@pytest.mark.parametrize('reason,cause,allowed',[
    ('worker_resume_metadata_unavailable',None,True),
    ('worker_resume_thread_unavailable',None,True),
    ('worker_resume_metadata_unavailable',FileNotFoundError('Missing optional session'),True),
    ('worker_resume_metadata_unavailable',ValueError('Original native session binding changed'),False),
    ('worker_resume_metadata_unavailable',PermissionError('Session access denied'),False),
    ('worker_resume_unsupported_backend',None,False),
])
def test_wake_session_fallback_preserves_hard_original_failure(tmp_path,monkeypatch,reason,cause,allowed):
    outcome=dict(thread_id='original',native_identity=dict(session=dict(thread_id='original')))
    backend=SimpleNamespace(recovery_capability=lambda kind:dict(status='supported'))
    monkeypatch.setattr(c,'native_outcome',lambda *args:pytest.fail('The outcome is already owned'))
    def unavailable(root,step,facts,**kwargs):
        assert facts==continuation._outcome_session_facts(outcome)
        assert kwargs['backend'] is backend
        error=continuation.ResumeUnavailable(reason)
        if cause is not None:raise error from cause
        raise error
    monkeypatch.setattr(continuation,'_session_from_facts',unavailable)
    if allowed:assert continuation._wake_session(tmp_path,1,outcome=outcome,backend=backend)==(None,reason)
    else:
        with pytest.raises(continuation.ResumeUnavailable,match=reason):
            continuation._wake_session(tmp_path,1,outcome=outcome,backend=backend)


def test_wake_session_thread_mismatch_cannot_select_new_context(tmp_path,monkeypatch):
    outcome=dict(thread_id='original',native_identity=dict(session=dict(thread_id='different')))
    monkeypatch.setattr(c,'native_outcome',lambda *args:pytest.fail('The outcome is already owned'))
    monkeypatch.setattr(continuation,'_session_from_facts',lambda *args,**kwargs:pytest.fail('Changed identity is a hard failure'))
    with pytest.raises(ValueError,match='original native thread'):
        continuation._wake_session(tmp_path,1,outcome=outcome,backend=None)


def test_wake_session_uses_owned_outcome_for_warm_session(tmp_path,monkeypatch):
    retained=dict(thread_id='original',home='frozen-home')
    outcome=dict(thread_id='original',native_identity=dict(session=retained,home='frozen-home'),
        native_thread_event=dict(thread_id='original'))
    backend=SimpleNamespace(recovery_capability=lambda kind:dict(status='supported'))
    monkeypatch.setattr(c,'native_outcome',lambda *args:pytest.fail('The outcome is already owned'))
    monkeypatch.setattr(continuation,'session',lambda *args:pytest.fail('Do not reopen the outcome'))
    def accepted(root,step,facts,**kwargs):
        assert facts==dict(session=retained,thread='original',home='frozen-home',
            thread_event=outcome['native_thread_event'])
        assert kwargs==dict(backend=backend,home=None,session_path=None,identity_proof=False)
        return retained
    monkeypatch.setattr(continuation,'_session_from_facts',accepted)
    assert continuation._wake_session(tmp_path,1,outcome=outcome,backend=backend)==(retained,None)
