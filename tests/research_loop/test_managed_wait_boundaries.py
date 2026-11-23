"""Host wait classification from retained originals; no native or backend runs."""
import json
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import budget, continuation, contracts as c, execution, managed_wait
from scidiscovery.research_loop import worker_execution_bridge as bridge


def test_wake_inlines_verified_public_result_without_changing_original_packet(tmp_path, monkeypatch):
    call_id='0001-exact-call'
    record=tmp_path/'original'
    accepted,completed,observed=(record/name for name in ('accepted.json','completed.json','observation.json'))
    c.write(accepted,dict(call_id=call_id));c.write(completed,dict(status='known_success'))
    c.write(observed,dict(status='known_success',accepted=dict(path=str(accepted)),completed=dict(path=str(completed))))
    artifact=tmp_path/'retained/result.json'
    c.write(artifact,dict(residual=0.002))
    outside=tmp_path/'private'
    outside.write_bytes(b'private diagnostics')
    symlink=artifact.with_name('stderr.txt')
    symlink.symlink_to(outside)
    descriptors=[SimpleNamespace(name=name,local_path=str(path),size_bytes=path.stat().st_size,media_type=media)
        for name,path,media in [('result.json',artifact,'application/json'),('stderr.txt',symlink,'text/plain')]]
    work=tmp_path/'worker'
    monkeypatch.setattr(c,'workspace',lambda *args:work)
    monkeypatch.setattr(c,'settings',lambda *args:dict(max_seconds=60))
    monkeypatch.setattr('scidiscovery.research_loop.shared_input_views.dynamic_root',lambda *args:None)
    monkeypatch.setattr(managed_wait,'_config',lambda *args:(None,dict(execution_interface={})))
    monkeypatch.setattr(managed_wait.e,'verify_observation',lambda *args,**kwargs:None)
    monkeypatch.setattr(managed_wait.e,'scientific_result',lambda *args:dict(status='known_success',call_id=call_id))
    monkeypatch.setattr(managed_wait.e,'scientific_outputs',lambda *args:descriptors)
    proof=managed_wait.e.proof(observed)
    summary=managed_wait.wake_packet(tmp_path,dict(step=1,worker_view_version=1),
        dict(execution_wake=dict(observations=[proof])))
    assert summary['omitted_count']==0
    row,=summary['executions']
    assert row['call_id']==call_id and row['status']=='known_success'
    assert json.loads(row['preview']['result.json']['text'])==dict(residual=0.002)
    assert row['preview'].keys()=={'result.json'}
    packet=c.read(work/'work/execution-results.json')
    assert packet['executions'][0]['result']==row['result_path']
    assert 'preview' not in packet['executions'][0]
    assert c.read(work/row['result_path'])==row['result']
    assert managed_wait.e.proof(observed)==proof


@pytest.mark.parametrize('status',['known_success','known_failed'])
def test_wake_generic_media_result_and_log_tails_follow_shared_preview_rule(tmp_path,status):
    result=tmp_path/'result.json';result.write_text('{"residual":0.002}')
    stderr=tmp_path/'stderr.txt';stderr.write_text('old stderr\n'+'x'*10_000+'\nFINAL ERROR\n')
    stdout=tmp_path/'stdout.txt';stdout.write_text('old stdout\n'+'y'*10_000+'\nFINAL STDOUT\n')
    binary=tmp_path/'binary';binary.write_bytes(b'text prefix\xff')
    ordinary=tmp_path/'ordinary.txt';ordinary.write_text('ordinary output')
    descriptors=[SimpleNamespace(name=name,local_path=str(path),size_bytes=path.stat().st_size,
        media_type='text/plain' if name=='ordinary.txt' else 'application/octet-stream')
        for name,path in [('ordinary.txt',ordinary),('stdout.txt',stdout),
            ('result.json',result),('stderr.txt',stderr)]]
    summary=managed_wait._wake_preview(tmp_path,'work/execution-results/exact-call',status,{},descriptors)
    previews=summary['preview']
    assert next(iter(previews))==('stderr.txt' if status=='known_failed' else 'result.json')
    assert previews['result.json']['text']==result.read_text()
    assert previews['stderr.txt']['text'].endswith('FINAL ERROR\n')
    assert previews['stdout.txt']['text'].endswith('FINAL STDOUT\n')
    assert 'ordinary.txt' not in previews
    bound=bridge.FAILED_OUTPUT_PREVIEW_BYTES if status=='known_failed' else bridge.OUTPUT_PREVIEW_BYTES
    assert len(json.dumps(previews,ensure_ascii=False,separators=(',',':')).encode())<=bound
    bad=[SimpleNamespace(name='result.json',local_path=str(binary),size_bytes=binary.stat().st_size,
        media_type='application/octet-stream')]
    assert 'preview' not in managed_wait._wake_preview(tmp_path,'work/execution-results/exact-call',status,{},bad)


def test_wake_preview_keeps_error_tail_when_serialized_budget_is_small(tmp_path):
    stderr=tmp_path/'stderr.txt';stderr.write_text('\\\"'*10_000+'\nFINAL ERROR\n')
    item=SimpleNamespace(name='stderr.txt',local_path=str(stderr),size_bytes=stderr.stat().st_size,
        media_type='application/octet-stream')
    summary=managed_wait._wake_preview(tmp_path,'work/execution-results/exact-call','known_failed',
        dict(detail='r'*500),[item],max_bytes=700)
    assert summary['preview']['stderr.txt']['text'].endswith('FINAL ERROR\n')
    assert 'result' not in summary
    assert len(json.dumps(summary,ensure_ascii=False,separators=(',',':')).encode())<=700


@pytest.mark.parametrize('status',['known_success','known_failed'])
def test_wake_large_result_preserves_both_log_summaries_with_shared_byte_bound(tmp_path,status):
    diagnostic='Exception context from the original captured call\n'+'e'*920+'\nFINAL STDERR\n'
    texts={'result.json':'{"score":0.8,"details":"'+'r'*9000+'"}',
        'stderr.txt':'\\"研究'*3000+'\n'+diagnostic,
        'stdout.txt':'\\"研究'*3000+'\nFINAL STDOUT\n'}
    descriptors=[]
    for name,text in texts.items():
        path=tmp_path/name;path.write_text(text)
        descriptors.append(SimpleNamespace(name=name,local_path=str(path),size_bytes=len(text.encode()),
            media_type='application/octet-stream'))
    summary=managed_wait._wake_preview(tmp_path,'work/execution-results/exact-call',status,{},descriptors)
    previews=summary['preview']
    assert previews['result.json']['text'].startswith('{"score":0.8')
    assert previews['stderr.txt']['text'].endswith('FINAL STDERR\n')
    assert previews['stdout.txt']['text'].endswith('FINAL STDOUT\n')
    assert next(iter(previews))==('stderr.txt' if status=='known_failed' else 'result.json')
    bound=bridge.FAILED_OUTPUT_PREVIEW_BYTES if status=='known_failed' else bridge.OUTPUT_PREVIEW_BYTES
    assert len(json.dumps(previews,ensure_ascii=False,separators=(',',':')).encode())<=bound
    if status=='known_failed':assert previews['stderr.txt']['text'].endswith(diagnostic)
    assert all((tmp_path/name).read_text()==text for name,text in texts.items())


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
    calls, ended = [], []
    def refused(root, step, proofs):
        calls.append((root, step, proofs))
        raise budget.NodeBudgetUnavailable('worker_resume_budget_unavailable')
    def end_wait(root, job, record, reason, **fields):
        ended.append((root, job, record, reason, fields))
    monkeypatch.setattr(continuation, 'wake_start', refused)
    monkeypatch.setattr(managed_wait, '_end_unresolved_wait', end_wait)
    assert managed_wait.wait_and_wake(tmp_path, 1) is None
    assert calls == [(tmp_path, 1, [managed_wait.e.proof(observed)])] and queries == []
    assert len(ended) == 1
    root, job, record, reason, fields = ended[0]
    assert (root, job, record, reason) == (tmp_path, dict(step=1, role='W'),
        tmp_path / 'native-evidence/001', 'managed_execution_wake_budget_unavailable')
    assert fields['states'] == {observed.parent.name: 'known_success'}
    assert fields['work_exit_reason'] == 'worker_resume_budget_unavailable'
    assert fields['public_error']['call_id'] == observed.parent.name
    assert fields['public_error']['code'] == reason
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
    assert 'call_id' not in result and 'poll_interval_seconds' not in result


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
    assert 'stage_intent=review' not in result['instruction']
    assert 'call_id' not in result and 'poll_interval_seconds' not in result


def test_progress_refusal_uses_existing_reflection_route_without_fabricating_question(monkeypatch):
    monkeypatch.setattr(managed_wait.e, 'Records', lambda *args: pytest.fail('Rejected request has no original to query'))
    result=managed_wait.handoff({},dict(status='review_required',accepted=False,
        reason='worker_progress_review_due'),'run')
    assert 'stage_intent=continue' in result['instruction']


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
