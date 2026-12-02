"""Mechanical provider transport checks; no model, auth or native-home access."""
import io
import ast
import hashlib
import json
from pathlib import Path
import time

import pytest

from scidiscovery.research_loop import backends
from scidiscovery.research_loop import native_app_server as rpc
from scidiscovery.research_loop import native_usage
from scidiscovery.research_loop import native_recovery
from scidiscovery.research_loop.native_usage import context


def declaration(tmp_path, *, resumed=None):
    return dict(command=['codex','app-server','--stdio'], model='fixture', cwd=str(tmp_path),
        sandbox='workspace-write', pending=tmp_path/'result.json', schema=None, resumed=resumed,
        config=dict(model_reasoning_effort='high',service_tier='priority',
            sandbox_workspace_write=dict(network_access=False,writable_roots=[])))


def started(d, thread='thread-one'):
    return dict(id=2,result=dict(thread=dict(id=thread,turns=[]),model=d['model'],cwd=d['cwd'],
        approvalPolicy='never',sandbox=dict(type='workspaceWrite',writableRoots=[],networkAccess=False),
        reasoningEffort='high',serviceTier='priority'))


def ready(tmp_path, *, resumed=None, multi_agent=None):
    emitted, sent = [], []
    d=declaration(tmp_path,resumed=resumed)
    if multi_agent is not None:d['config']['features']=dict(multi_agent=multi_agent)
    transport=rpc.Transport(d,emit=emitted.append,send=sent.append)
    transport.initialize()
    transport.receive(dict(id=1,result={}), 'Private prompt')
    transport.receive(started(d,thread=resumed or 'thread-one'),'Private prompt')
    transport.receive(dict(id=3,result=dict(turn=dict(id='turn-one',items=[],status='inProgress'))),'Private prompt')
    return transport,d,emitted,sent


def test_current_turn_advice_is_queued_once_without_a_new_turn(tmp_path):
    transport, declaration, events, sent = ready(tmp_path)
    request = dict(input_id='a' * 32, payload='Compare the alternate explanation.',
        payload_sha256=hashlib.sha256(b'Compare the alternate explanation.').hexdigest(),
        binding=dict(channel_id='b' * 32, thread='thread-one', turn='turn-one'))
    transport.queue_input(request)
    request_id = sent[-1]['id']
    assert sent[-1]['method'] == 'turn/steer'
    assert sent[-1]['params']['expectedTurnId'] == 'turn-one'
    raw = (json.dumps(dict(id=request_id, result=dict(turnId='turn-one',
        ignored=dict(tool_body='SECRET_OPAQUE')))) + '\n').encode()
    for selected in rpc.native_lines(io.BytesIO(raw)):
        transport.receive(selected, 'Private prompt')
    transport.queue_input(request)
    assert [event['status'] for event in events if event['type'] == 'turn.input'] == ['submitting', 'accepted']
    assert [item['method'] for item in sent].count('turn/steer') == 1
    assert [item['method'] for item in sent].count('turn/start') == 1
    assert transport.turn == 'turn-one' and not transport.finished
    assert not declaration['pending'].exists()
    wire = (json.dumps(events[-1]) + '\n').encode()
    selected = backends.CodexEvents().feed(wire)
    assert backends.Codex.event(None, selected[0]) == dict(turn_input=events[-1])


@pytest.mark.parametrize('uncertainty',['send_failure','missing_ack'])
def test_advice_uncertainty_retains_safe_cause_without_failing_or_replaying_main_turn(tmp_path,uncertainty):
    transport,_,events,sent=ready(tmp_path)
    request=dict(input_id='a'*32,payload='Private advice prompt',
        payload_sha256=hashlib.sha256(b'Private advice prompt').hexdigest(),
        binding=dict(channel_id='b'*32,thread='thread-one',turn='turn-one'))
    attempts=[]
    send=transport.send
    def steer(value):
        attempts.append(value['method'])
        if uncertainty=='send_failure':
            raise OSError(5,'Private advice prompt cookie=private-cookie','/private/native/socket')
        send(value)
    transport.send=steer
    transport.queue_input(request)
    if uncertainty=='missing_ack':transport.finish_inputs()
    transport.queue_input(request)
    receipt=events[-1]
    assert receipt['type']=='turn.input' and receipt['status']=='unknown'
    assert receipt['input_id']==request['input_id']
    if uncertainty=='send_failure':
        assert receipt['public_error']['code']=='OSError'
        assert 'errno=5' in receipt['public_error']['diagnostic']
    else:
        assert receipt['public_error']['code']=='steer_acknowledgement_missing'
    assert attempts==['turn/steer']
    assert not transport.finished and not transport.completed
    assert transport.turn=='turn-one'
    assert [item['method'] for item in sent].count('turn/start')==1
    assert not any(event['type']=='transport.diagnostic' for event in events)
    assert all(private not in json.dumps(events) for private in
        ('Private advice prompt','private-cookie','/private/native/socket'))


def test_real_typed_latest_context_reaches_neutral_meter_without_cumulative_ratio(tmp_path):
    transport,d,events,sent=ready(tmp_path)
    transport.receive(dict(method='thread/tokenUsage/updated',params=dict(threadId=transport.thread,
        turnId=transport.turn,tokenUsage=dict(last=dict(totalTokens=42),
            total=dict(totalTokens=900000),modelContextWindow=100))), 'Private prompt')
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    meter=adapter.meter(tmp_path,tmp_path,context_state=None)
    meter.bind_thread(transport.thread);meter.bind_turn(transport.turn)
    normalized=backends.Codex.event(None,events[-1])
    meter.observe_context(normalized['context'])
    observation=meter.snapshot()
    assert observation['context']['ratio']==.42
    assert observation['tokens']==dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)
    assert observation['context']['current_window'] is True
    assert 'Private prompt' not in json.dumps(events)
    assert sent[0]['method']=='initialize'
    assert [item['method'] for item in sent].count('turn/start')==1


def test_optional_unknown_capacity_and_mismatched_identity_never_make_percentage(tmp_path):
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    meter=adapter.meter(tmp_path,tmp_path,context_state=None)
    meter.bind_thread('thread-one');meter.bind_turn('turn-one')
    for capacity,thread in [(None,'thread-one'),(100,'foreign-thread')]:
        meter.observe_context(dict(status='last_reported',total_tokens=90,model_context_window=capacity,
            thread_id=thread,turn_id='turn-one',current_window=True))
        assert meter.snapshot()['context']==dict(status='unavailable')


def test_compaction_clears_sample_and_foreign_turn_cannot_restore_it(tmp_path):
    meter=backends.EventUsage()
    meter.bind_thread('thread-one');meter.bind_turn('turn-one')
    sample=dict(status='last_reported',total_tokens=85,model_context_window=100,
        thread_id='thread-one',turn_id='turn-one',current_window=True)
    meter.observe_context(sample)
    assert context(meter.snapshot()['context'])['ratio']==.85
    meter.invalidate_context()
    assert meter.snapshot()['context']==dict(status='unavailable')
    meter.observe_context(dict(sample,turn_id='old-turn'))
    assert meter.snapshot()['context']==dict(status='unavailable')


def test_uncertain_turn_submission_is_not_repeated_and_no_terminal_is_invented(tmp_path):
    transport,d,events,sent=ready(tmp_path)
    with pytest.raises(ValueError,match='submission response'):
        transport.receive(dict(id=3,error=dict(code=-32600,message='Private body')),'Private prompt')
    assert [item['method'] for item in sent].count('turn/start')==1
    assert not transport.finished
    assert not any(item['type']=='turn.completed' for item in events)
    assert not d['pending'].exists()


@pytest.mark.parametrize('change',[
    dict(model='different'),dict(cwd='/different'),dict(approvalPolicy='on-request'),
    dict(reasoningEffort='low'),dict(serviceTier='default'),
    dict(sandbox=dict(type='workspaceWrite',writableRoots=['/private'],networkAccess=False)),
    dict(sandbox=dict(type='workspaceWrite',writableRoots=[],networkAccess=True))])
def test_native_permission_profile_mismatch_stops_before_turn_start(tmp_path,change):
    d=declaration(tmp_path);sent=[];events=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.receive(dict(id=1,result={}), 'Private prompt')
    message=started(d);message['result'].update(change)
    with pytest.raises(ValueError):transport.receive(message,'Private prompt')
    assert not any(item['method']=='turn/start' for item in sent)
    assert events[-1]['mismatch_fields']
    assert set(events[-1]['mismatch_fields'])<=set(['history','cwd','model','approval_policy','resume_thread',
        'reasoning_effort','service_tier','sandbox_shape','sandbox_type','sandbox_network','sandbox_roots',
        'sandbox_slash_tmp','sandbox_tmpdir'])


def test_explicit_default_tier_accepts_present_native_null_and_preserves_wire_fact(tmp_path):
    d=declaration(tmp_path);d['config']['service_tier']='default';sent=[];events=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.receive(dict(id=1,result={}), 'Private prompt')
    message=started(d);message['result']['serviceTier']=None
    transport.receive(message,'Private prompt')
    assert any(item['method']=='turn/start' for item in sent)
    event=events[-1]
    assert event['requested_profile']['service_tier']=='default'
    assert event['effective_profile']['service_tier']=='default'
    assert event['service_tier_wire_classification']=='null'
    outcome=dict(thread_id=transport.thread,native_identity=dict(participant_scope=rpc.SCOPE))
    intent=dict(native_profile=event['requested_profile'])
    assert backends.Codex.validate_participant_event(event,outcome,intent,tmp_path)==('codex_exec',transport.thread)
    with pytest.raises(ValueError):
        backends.Codex.validate_participant_event(dict(event,service_tier_wire_classification='priority'),outcome,intent,tmp_path)


@pytest.mark.parametrize('requested',['priority','flex','default'])
@pytest.mark.parametrize('wire',['null','missing','other'])
def test_tier_projection_never_treats_missing_or_nonstandard_tier_as_default(tmp_path,requested,wire):
    if requested=='default' and wire=='null':return
    d=declaration(tmp_path);d['config']['service_tier']=requested;sent=[];events=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.receive(dict(id=1,result={}), 'Private prompt')
    message=started(d)
    if wire=='missing':message['result'].pop('serviceTier')
    else:message['result']['serviceTier']=None if wire=='null' else 'other'
    with pytest.raises(ValueError):transport.receive(message,'Private prompt')
    assert not any(item['method']=='turn/start' for item in sent)
    assert 'service_tier' in events[-1]['mismatch_fields']


def test_inherited_tier_does_not_become_an_explicit_default(tmp_path):
    d=declaration(tmp_path);d['config'].pop('service_tier');sent=[];events=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.receive(dict(id=1,result={}), 'Private prompt')
    message=started(d);message['result']['serviceTier']=None
    transport.receive(message,'Private prompt')
    assert events[-1]['requested_profile']['service_tier'] is None
    assert events[-1]['effective_profile']['service_tier'] is None
    assert 'serviceTier' not in next(item for item in sent if item['method']=='turn/start')['params']


def test_exact_resume_has_no_history_and_cannot_change_native_identity(tmp_path):
    transport,d,events,sent=ready(tmp_path,resumed='thread-one')
    request=next(item for item in sent if item['method']=='thread/resume')
    assert request['params']['excludeTurns'] is True
    assert request['params']['threadId']=='thread-one'
    assert events[0]['requested_thread_id']=='thread-one'
    assert events[0]['transport']=='codex_app_server'
    assert events[0]['rpc_method']=='thread/resume'


@pytest.mark.parametrize('first_binding',['response','notification'])
def test_resume_usage_before_current_turn_binding_stays_unqualified(tmp_path,first_binding):
    d=declaration(tmp_path,resumed='thread-one');events=[];sent=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.initialize()
    transport.receive(dict(id=1,result={}), 'Private prompt')
    transport.receive(started(d),'Private prompt')

    def receive_wire(message):
        wire=(json.dumps(message)+'\n').encode()
        for selected in rpc.native_lines(io.BytesIO(wire)):
            transport.receive(selected,'Private prompt')

    def usage(turn,used):
        return dict(method='thread/tokenUsage/updated',params=dict(threadId='thread-one',turnId=turn,
            tokenUsage=dict(last=dict(totalTokens=used),modelContextWindow=100)))

    # A resumed thread can report its previous usage while turn/start is
    # awaiting its response and turn/started notification. Neither that sample
    # nor an early sample naming the eventual new turn may bind the new turn.
    receive_wire(usage('previous-turn',90))
    receive_wire(usage('turn-one',80))
    assert transport.turn is None
    assert [event['type'] for event in events]==['thread.started']
    assert not transport.finished and not d['pending'].exists()

    response=dict(id=3,result=dict(turn=dict(id='turn-one',items=[],status='inProgress')))
    notification=dict(method='turn/started',params=dict(threadId='thread-one',
        turn=dict(id='turn-one',items=[],status='inProgress')))
    first,second=(response,notification) if first_binding=='response' else (notification,response)
    receive_wire(first)
    assert transport.turn=='turn-one'
    assert [event['type'] for event in events]==['thread.started','turn.started']
    receive_wire(usage('turn-one',42))
    assert events[-1]['context']['total_tokens']==42
    assert events[-1]['context']['turn_id']=='turn-one'
    assert events[-1]['context']['current_window'] is True
    receive_wire(second)
    assert sum(event['type']=='turn.started' for event in events)==1
    assert not any(event['type']=='turn.completed' for event in events)
    assert not d['pending'].exists()

    receive_wire(dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(type='agentMessage',text='{"summary":"Fixture"}',phase='final_answer'))))
    receive_wire(dict(method='turn/completed',params=dict(threadId='thread-one',
        turn=dict(id='turn-one',items=[],status='completed'))))
    assert transport.finished and transport.completed
    assert json.loads(d['pending'].read_text())==dict(summary='Fixture')
    assert [item['method'] for item in sent].count('thread/resume')==1
    assert [item['method'] for item in sent].count('turn/start')==1


@pytest.mark.parametrize('bound,thread,turn,error',[
    (False,'foreign-thread','previous-turn','thread changed'),
    (True,'foreign-thread','turn-one','thread changed'),
    (True,'thread-one','foreign-turn','turn changed')])
def test_resume_context_identity_mismatch_still_stops(tmp_path,bound,thread,turn,error):
    d=declaration(tmp_path,resumed='thread-one');events=[];sent=[]
    transport=rpc.Transport(d,emit=events.append,send=sent.append)
    transport.receive(dict(id=1,result={}), 'Private prompt')
    transport.receive(started(d),'Private prompt')
    if bound:
        transport.receive(dict(id=3,result=dict(turn=dict(id='turn-one'))),'Private prompt')
    with pytest.raises(ValueError,match=error):
        transport.receive(dict(method='thread/tokenUsage/updated',params=dict(threadId=thread,turnId=turn,
            tokenUsage=dict(last=dict(totalTokens=42),modelContextWindow=100))),'Private prompt')
    assert not any(event['type'] in {'context.reported','turn.completed'} for event in events)
    assert not transport.finished and not d['pending'].exists()
    assert [item['method'] for item in sent].count('turn/start')==1


@pytest.mark.parametrize('multi_agent',[False,'true'])
def test_other_thread_filter_requires_explicit_boolean_multi_agent(tmp_path,multi_agent):
    transport,_,_,_=ready(tmp_path,multi_agent=multi_agent)
    with pytest.raises(ValueError,match='thread changed'):
        transport.receive(dict(method='turn/started',params=dict(threadId='child-thread',
            turn=dict(id='child-turn'))),'Private prompt')


@pytest.mark.parametrize('method,params,error', [
    ('turn/completed', dict(threadId='thread-one', turn=dict(id='foreign-turn', status='completed')), 'turn changed'),
    ('thread/tokenUsage/updated', dict(threadId='thread-one', turnId=None), 'identity unavailable'),
    ('turn/started', dict(threadId='invalid/thread', turn=dict(id='child-turn')), 'thread changed'),
])
def test_multi_agent_control_identity_checks_remain_strict(tmp_path,method,params,error):
    transport,d,events,_=ready(tmp_path,multi_agent=True)
    with pytest.raises(ValueError,match=error):
        transport.receive(dict(method=method,params=params),'Private prompt')
    assert not transport.finished and not d['pending'].exists()
    assert [event['type'] for event in events]==['thread.started','turn.started']


def test_multi_agent_filter_keeps_rpc_global_error_and_unbound_thread_handling(tmp_path):
    transport,d,events,_=ready(tmp_path,multi_agent=True)
    with pytest.raises(ValueError,match='submission response'):
        transport.receive(dict(id=3,method='turn/started',params=dict(threadId='child-thread'),
            result=dict(turn=dict(id='child-turn'))),'Private prompt')
    with pytest.raises(ValueError,match='notification metadata invalid'):
        transport.receive(dict(method='error',params=None),'Private prompt')
    transport.receive(dict(method='error',params={}), 'Private prompt')
    assert events[-1]==dict(type='error',error=dict(message='Native app-server error'))
    transport.receive(dict(method='error',params=dict(threadId=transport.thread,turnId=transport.turn,
        error=dict(codexErrorInfo='usageLimitExceeded'))),'Private prompt')
    assert events[-1]['error']['code']=='usage_limit_exceeded'
    unbound=rpc.Transport(d,emit=events.append,send=lambda message:None)
    with pytest.raises(ValueError,match='thread changed'):
        unbound.receive(dict(method='turn/started',params=dict(threadId='child-thread',
            turn=dict(id='child-turn'))),'Private prompt')
    assert unbound.thread is None and unbound.turn is None
    assert not transport.finished and not d['pending'].exists()


def test_new_transport_proof_binds_frozen_profile_and_keeps_same_thread_identity(tmp_path):
    transport,d,events,sent=ready(tmp_path)
    event=events[0]
    intent=dict(native_profile=dict(model='fixture',reasoning_effort='high',service_tier='priority'))
    outcome=dict(thread_id=transport.thread,native_identity=dict(participant_scope=rpc.SCOPE))
    verifier=backends.participant_provider(outcome['native_identity'])
    assert verifier.authorship_proof_kind(outcome['native_identity'])=='native_app_server_hooks_v1'
    assert verifier.validate_participant_event(event,outcome,intent,tmp_path)==('codex_exec',transport.thread)
    legacy=dict(outcome,native_identity=dict(participant_scope='codex_exec_single_agent_v1'))
    assert verifier.validate_participant_event(dict(type='thread.started',thread_id=transport.thread),legacy,{},tmp_path)==('codex_exec',transport.thread)
    with pytest.raises(ValueError):verifier.validate_participant_event(event,outcome,{},tmp_path)
    with pytest.raises(ValueError):verifier.validate_participant_event(dict(event,requested_thread_id='foreign'),outcome,intent,tmp_path)
    with pytest.raises(ValueError):verifier.validate_participant_event(dict(event,effective_profile=dict(model='other')),outcome,intent,tmp_path)


def test_new_authorship_proof_keeps_exact_intent_and_process_binding(tmp_path):
    from scidiscovery.research_loop import formal_review,qualification
    transport,d,events,sent=ready(tmp_path)
    event=events[0]
    session=dict(source='native_metadata_hooks',workspace=str(tmp_path),thread_id=transport.thread)
    outcome=dict(thread_id=transport.thread,native_identity=dict(participant_scope=rpc.SCOPE,session=session),
        native_thread_event=event,budget_notification=dict(status='available'))
    intent=dict(task_ref=dict(path='jobs/001.json',sha256='original-task'),
        native_profile=dict(model='fixture',reasoning_effort='high',service_tier='priority'))
    row=dict(attempt=0,intent=dict(path='native-intent.json'),outcome=dict(path='native-outcome.json'),
        proof_kind='native_app_server_hooks_v1',session=dict(session,thread_event=event))
    metadata=dict(version=1,kind=row['proof_kind'],intent=row['intent'],outcome=row['outcome'],session=row['session'])
    process=dict(task_ref=intent['task_ref'])
    assert formal_review._metadata_participant(row,metadata,outcome,intent,process,tmp_path,row['intent'])==('codex_exec',transport.thread)
    with pytest.raises(qualification.IntegrityError):
        formal_review._metadata_participant(row,metadata,outcome,intent,dict(task_ref={'path':'other'}),tmp_path,row['intent'])


def test_opaque_tool_and_input_events_never_enter_json_decoder(monkeypatch):
    monkeypatch.setattr(rpc.json,'loads',lambda value:pytest.fail('Opaque event decoded'))
    opaque=(b'{"method":"item/completed","params":{"threadId":"thread-one","turnId":"turn-one",'
        b'"item":{"type":"mcpToolCall","arguments":"SECRET","result":"SECRET"}}}\n')
    assert list(rpc.native_lines(io.BytesIO(opaque)))==[]
    assert list(rpc.native_lines(io.BytesIO(b'{"method":"item/commandExecution/outputDelta","params":{"delta":"SECRET"}}\n')))==[]


def test_metadata_projection_never_decodes_preview_or_opaque_error(monkeypatch):
    original=json.loads
    def guarded(value):
        assert b'SECRET' not in value if isinstance(value,bytes) else 'SECRET' not in value
        return original(value)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    raw=b'{"id":2,"result":{"thread":{"id":"thread-one","turns":[],"preview":"SECRET"},"extra":{"body":"SECRET"}}}'
    assert rpc.metadata_json(raw)==dict(id=2,result=dict(thread=dict(id='thread-one',turns=[])))


def test_terminal_requires_genuine_completed_turn_and_public_final(tmp_path):
    transport,d,events,sent=ready(tmp_path)
    transport.receive(dict(method='item/completed',params=dict(threadId=transport.thread,turnId=transport.turn,
        item=dict(type='agentMessage',id='msg-one',text='{"summary":"Fixture"}',phase='final_answer'))),'Private prompt')
    assert not d['pending'].exists()
    transport.receive(dict(method='turn/completed',params=dict(threadId=transport.thread,
        turn=dict(id=transport.turn,items=[],status='completed'))),'Private prompt')
    assert transport.finished and json.loads(d['pending'].read_text())==dict(summary='Fixture')
    assert events[-1]==dict(type='turn.completed',native_terminal=True)


@pytest.mark.parametrize('status,category,action',[
    ('failed','unknown','retry'),('interrupted','incomplete','continue')])
@pytest.mark.parametrize('quota',[False,True])
def test_native_terminal_status_uses_its_finite_recovery_allowance(
        tmp_path,monkeypatch,status,category,action,quota):
    """The real shim projects a typed terminal before the ordinary arbiter."""
    d=declaration(tmp_path);output=io.StringIO()
    terminal=dict(id='turn-one',status=status,
        error=dict(codexErrorInfo='usageLimitExceeded' if quota else None,
            message='SECRET_NATIVE_BODY',additionalDetails='SECRET_DETAIL'))
    rows=[dict(id=1,result={}),started(d),dict(id=3,result=dict(turn=dict(id='turn-one'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=terminal))]
    class Process:
        def __init__(self):
            self.stdin=io.BytesIO()
            self.stdout=io.BytesIO(b''.join((json.dumps(row)+'\n').encode() for row in rows))
        def poll(self):return 0
        def wait(self,timeout):return 0
    process=Process();launches=[]
    def launch(*args,**kwargs):
        launches.append(args[0]);return process
    monkeypatch.setattr(rpc,'invocation',lambda argv:d)
    monkeypatch.setattr(rpc.subprocess,'Popen',launch)
    assert rpc.run([],'Private prompt',output=output)==1
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    assert events[-2]['type']=='turn.'+status
    failure=backends.Codex.event(None,events[-2])['failure']
    diagnostic=backends.Codex.event(None,events[-1])['transport_diagnostic']
    assert diagnostic['original_call_state']=='terminal'
    assert diagnostic['code']=='native_execution_stopped'
    assert diagnostic['next_action']=='inspect_terminal_original'
    outcome=dict(terminal_observed=False,native_failure=failure,technical_diagnostic=diagnostic)
    limits=native_recovery.policy(dict(max_continues=1,max_retries=1,initial_backoff_seconds=0))
    used=native_recovery.counters([])
    decision=native_recovery.decision(outcome,limits,used,session_available=True)
    if quota:
        assert failure['category']=='permanent'
        assert decision['action']=='stop' and decision['reason']=='provider_quota_exhausted'
    else:
        assert failure['category']==category and decision['action']==action
        used=native_recovery.counters([dict(automatic_recovery=dict(
            action=decision['action'],wait_seconds=decision['delay_seconds']))])
        assert used==dict(continues=int(action=='continue'),retries=int(action=='retry'),wait_seconds=0.)
        exhausted=native_recovery.decision(outcome,limits,used,session_available=True)
        assert exhausted['action']=='stop' and exhausted['reason']=='automatic_recovery_'+action+'_limit'
    assert len(launches)==1 and not d['pending'].exists()
    assert 'SECRET' not in output.getvalue() and 'Private prompt' not in output.getvalue()


def test_terminal_hydration_skips_opaque_items_and_preserves_exact_metadata(monkeypatch):
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    raw=(b'{"method":"turn/completed","params":{"threadId":"thread-one","turn":{"id":"turn-one","items":[{"type":"mcpToolCall","arguments":"'
        +b'SECRET_BODY'*10000+b'"}],"status":"completed","error":{"message":"SECRET_ERROR"}}}}\n')
    assert rpc.selected_line(raw) is True
    assert list(rpc.native_lines(io.BytesIO(raw)))==[dict(method='turn/completed',params=dict(threadId='thread-one',
        turn=dict(id='turn-one',status='completed',error={}))) ]


# Official protocol leaves (no provider request or private native log):
# https://raw.githubusercontent.com/openai/codex/main/codex-rs/app-server-protocol/schema/json/v2/ErrorNotification.json
# https://raw.githubusercontent.com/openai/codex/main/codex-rs/app-server-protocol/schema/json/v2/TurnCompletedNotification.json
@pytest.mark.parametrize('phase',['notification','terminal'])
def test_typed_hard_quota_reaches_stop_without_decoding_opaque_error(tmp_path,monkeypatch,phase):
    transport,d,events,sent=ready(tmp_path)
    error=dict(codexErrorInfo='usageLimitExceeded',message='SECRET_NATIVE_BODY',
        additionalDetails='SECRET_ADDITIONAL_DETAILS',headers=dict(Authorization='SECRET_TOKEN'))
    if phase=='notification':
        wire=dict(method='error',params=dict(threadId=transport.thread,turnId=transport.turn,
            error=error,willRetry=False))
    else:
        wire=dict(method='turn/completed',params=dict(threadId=transport.thread,
            turn=dict(id=transport.turn,status='failed',error=error,
                items=[dict(type='mcpToolCall',arguments='SECRET_TOOL_BODY'*10000)])))
    raw=(json.dumps(wire)+'\n').encode()
    loads=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET' not in value
        return loads(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    for selected in rpc.native_lines(io.BytesIO(raw)):
        transport.receive(selected,'Private prompt')
    failure=backends.Codex.event(None,events[-1])['failure']
    assert failure['codes']==['usage_limit_exceeded'] and failure['category']=='permanent'
    decision=native_recovery.decision(dict(terminal_observed=False,native_failure=failure),
        native_recovery.policy({}),dict(continues=0,retries=0,wait_seconds=0.),
        session_available=False,new_context_available=True)
    assert decision['action']=='stop' and decision['reason']=='provider_quota_exhausted'
    assert 'SECRET' not in json.dumps(events) and not d['pending'].exists()
    assert [item['method'] for item in sent].count('turn/start')==1
    assert transport.completed is False


@pytest.mark.parametrize('phase',['notification','terminal'])
@pytest.mark.parametrize('info',['rateLimitExceeded',None,dict(httpConnectionFailed=dict(httpStatusCode=429)),
    dict(other=dict(body='SECRET_OPAQUE_BODY'))])
def test_nonquota_provider_error_leaves_remain_opaque_and_recoverable(tmp_path,monkeypatch,phase,info):
    transport,_,events,_=ready(tmp_path)
    error=dict(codexErrorInfo=info,message='SECRET_NATIVE_BODY',additionalDetails='SECRET_DETAIL')
    wire=(dict(method='error',params=dict(threadId=transport.thread,turnId=transport.turn,error=error))
        if phase=='notification' else dict(method='turn/completed',params=dict(threadId=transport.thread,
            turn=dict(id=transport.turn,status='failed',error=error))))
    loads=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET' not in value
        return loads(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    for selected in rpc.native_lines(io.BytesIO((json.dumps(wire)+'\n').encode())):
        transport.receive(selected,'Private prompt')
    failure=backends.Codex.event(None,events[-1])['failure']
    assert not native_recovery.provider_quota_exhausted(failure)
    decision=native_recovery.decision(dict(terminal_observed=False,native_failure=failure),
        native_recovery.policy({}),dict(continues=0,retries=0,wait_seconds=0.),session_available=True)
    assert decision['action']=='retry' and 'SECRET' not in json.dumps(events)


@pytest.mark.parametrize('field',['threadId','turnId'])
def test_quota_notification_cannot_borrow_a_foreign_native_call(tmp_path,field):
    transport,_,events,_=ready(tmp_path)
    params=dict(threadId=transport.thread,turnId=transport.turn,
        error=dict(codexErrorInfo='usageLimitExceeded'))
    params[field]='foreign-original'
    for selected in rpc.native_lines(io.BytesIO((json.dumps(dict(method='error',params=params))+'\n').encode())):
        transport.receive(selected,'Private prompt')
    failure=backends.Codex.event(None,events[-1])['failure']
    assert not native_recovery.provider_quota_exhausted(failure)
    assert transport.thread=='thread-one' and transport.turn=='turn-one'


def test_transport_diagnostics_keep_exact_stage_code_and_safe_exception_type(monkeypatch,capsys):
    def failed(*args,**kwargs):
        error=ValueError('SECRET_NATIVE_BODY /private/binding')
        error._scid_transport_stage='turn_completion'
        raise error
    monkeypatch.setattr(rpc,'run',failed)
    monkeypatch.setattr(rpc.sys,'stdin',io.StringIO('Private prompt'))
    assert rpc.main([])==1
    captured=capsys.readouterr()
    for public in (captured.out,captured.err):
        assert 'SECRET' not in public and '/private' not in public and 'Private prompt' not in public
    error=json.loads(captured.err.split(': ',1)[1])
    assert error['error_stage']=='turn_completion' and error['error_code']=='native_projection_invalid'
    assert set(error)=={'error_stage','error_code','public_error'}
    assert error['public_error']['code']=='ValueError'
    assert json.loads(captured.out)['diagnostic']['public_error']==error['public_error']


@pytest.mark.parametrize('tail,code',[
    (b'"'+b'x'*257+b'"}}}\n','metadata_invalid'),
    (b'"'+b'\\u0078'*257+b'"}}}\n','metadata_invalid'),
    (b'"msg","id":"again"}}}\n','assistant_metadata_duplicated'),
    (b'"msg";"text":"unused"}}}\n','assistant_metadata_separator_invalid'),
    (b'"bad\\q"}}}\n','assistant_escape_invalid'),
    (b'"bad\\u12zz"}}}\n','assistant_unicode_invalid'),
    (b'"bad\\udc00"}}}\n','assistant_surrogate_invalid'),
    (b'"bad\x01"}}}\n','assistant_control_character_invalid'),
    (b'"unfinished','assistant_string_incomplete'),
    (b'{} }}}\n','assistant_metadata_must_be_scalar'),
    (b'"msg","text":123}}}\n','assistant_text_must_be_string'),
    (b'"msg",bad:1}}}\n','assistant_string_invalid'),
    (b'1'*257+b'}}}\n','assistant_scalar_invalid'),
    (b'}}}\n','assistant_scalar_missing'),
    (b'"msg"}}}extra\n','assistant_trailing_bytes'),
])
def test_fixed_projection_failures_reach_transport_with_safe_reason(tmp_path,monkeypatch,tail,code):
    wire=(b'{"method":"item/completed","params":{"threadId":"thread-one","turnId":"turn-one",'
        b'"item":{"type":"agentMessage","id":'+tail)
    _run_diagnostic_fixture(tmp_path,monkeypatch,wire,code,'event_projection')


@pytest.mark.parametrize('wire,code,phase',[
    (b'{"method":"error","params":null}\n','notification_metadata_invalid','native_notification'),
    (b'{"method":"turn/completed","params":{"threadId":"thread-one","turn":{"id":"turn-one",'
        b'"status":"completed"}}}\n','final_unavailable','turn_completion'),
    (b'{"method":"error","params":{"threadId":{}}}\n','metadata_scalar_invalid','event_projection'),
    (b'{"id":1,"result":{},"result":{}}\n','metadata_key_invalid','event_projection'),
    (b'{"id":1,"result":{bad:1}}\n','metadata_object_invalid','event_projection'),
    (b'{"id":1,"result":{};"error":{}}\n','metadata_separator_invalid','event_projection'),
    (b'{"id":1,"result":{"thread":{"turns":[1]}}}\n','metadata_history_items_unexpected','event_projection'),
    (b'{"id":1,"result":{"sandbox":{"writableRoots":[1]}}}\n','metadata_roots_invalid','event_projection'),
    (b'{"id":1,"result":{}}extra\n','metadata_trailing_bytes','event_projection'),
])
def test_fixed_metadata_and_transport_errors_keep_actual_phase(tmp_path,monkeypatch,wire,code,phase):
    _run_diagnostic_fixture(tmp_path,monkeypatch,wire,code,phase)


def test_arbitrary_projection_valueerror_keeps_private_text_out_of_transport(tmp_path,monkeypatch):
    native_lines=rpc.native_lines
    def broken_reader(stream):
        yield from native_lines(stream)
        raise ValueError('SECRET_NATIVE_BODY cookie=private-cookie /private/native/binding')
    monkeypatch.setattr(rpc,'native_lines',broken_reader)
    _run_diagnostic_fixture(tmp_path,monkeypatch,b'','native_projection_invalid','event_projection')


def _run_diagnostic_fixture(tmp_path,monkeypatch,wire,code,phase):
    """In-memory child fixture exercises run/reader/transport; no live service."""
    d=declaration(tmp_path);output=io.StringIO();submitted=[];launched=[]
    handshake=[dict(id=1,result={}),started(d),dict(id=3,result=dict(turn=dict(id='turn-one')))]
    payload=b''.join((json.dumps(message)+'\n').encode() for message in handshake)+wire
    class Input(io.BytesIO):
        def write(self,data):
            submitted.append(json.loads(data))
            return super().write(data)
    class Process:
        def __init__(self):
            self.stdin=Input();self.stdout=io.BytesIO(payload);self.waits=[]
        def poll(self):return 0
        def wait(self,timeout):self.waits.append(timeout);return 0
    process=Process()
    def launch(*args,**kwargs):
        launched.append(args[0]);return process
    monkeypatch.setattr(rpc,'invocation',lambda argv:d)
    monkeypatch.setattr(rpc.subprocess,'Popen',launch)
    with pytest.raises(ValueError) as failure:
        rpc.run([],'Private prompt',output=output)
    assert failure.value._scid_transport_stage==phase
    assert failure.value._scid_diagnostic_emitted is True
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    diagnostic=events[-1]['diagnostic']
    assert events[-1]['type']=='transport.diagnostic'
    assert diagnostic==dict(phase=phase,code=code,original_call_state='unknown',
        thread_bound=True,turn_bound=True,public_error=diagnostic['public_error'])
    assert diagnostic['public_error']['code']=='ValueError'
    reason=diagnostic['public_error']['diagnostic']
    if not (code=='native_projection_invalid'):
        assert reason=='ValueError: '+code.replace('_',' ')
    public=backends.Codex.event(None,events[-1])['transport_diagnostic']
    assert public==dict(diagnostic,next_action='reconcile_original_without_replay')
    stop=native_usage.actionable_stop(dict(technical_diagnostic=public))
    assert stop==dict(public,category='technical',budgets_preserved=True,
        original_records=['native-intent.json','native-outcome.json'])
    assert all(private not in output.getvalue() for private in
        ('Private prompt','SECRET_NATIVE_BODY','private-cookie','/private/native/binding'))
    assert len(launched)==1
    assert [message['method'] for message in submitted].count('turn/start')==1
    assert not any(event['type'] in {'turn.completed','turn.failed'} for event in events)
    assert not d['pending'].exists()
    assert process.stdin.closed and process.stdout.closed and process.waits==[2]


def test_all_fixed_shim_errors_survive_public_consumer_and_dynamic_code_is_rejected(tmp_path):
    # Exact source only: this supplements real wire cases with producer/consumer
    # vocabulary coverage, including fixed launch errors that occur before run.
    tree=ast.parse(Path(rpc.__file__).read_text())
    literals={node.exc.args[0].value for node in ast.walk(tree)
        if isinstance(node,ast.Raise) and isinstance(node.exc,ast.Call)
        and isinstance(node.exc.func,ast.Name) and node.exc.func.id=='ValueError'
        and node.exc.args and isinstance(node.exc.args[0],ast.Constant)
        and isinstance(node.exc.args[0].value,str)}
    assert literals
    transport,_,events,_=ready(tmp_path)
    for literal in literals:
        error=ValueError(literal)
        code=rpc.diagnostic_code(error)
        assert code!='native_projection_invalid'
        transport.diagnostic('event_projection',code,error=error)
        public=backends.Codex.event(None,events[-1])['transport_diagnostic']
        assert public['code']==code
        assert public['public_error']==dict(code='ValueError',diagnostic='ValueError: '+code.replace('_',' '))
        assert public['original_call_state']=='unknown'
        assert public['thread_bound'] and public['turn_bound']
        assert native_usage.actionable_stop(dict(technical_diagnostic=public))['code']==code
    private='SECRET_DYNAMIC_CODE /private/native/binding'
    transport.diagnostic('event_projection',private,error=ValueError(private))
    assert backends.Codex.event(None,events[-1])=={}
    assert native_usage.actionable_stop(dict(technical_diagnostic=events[-1]['diagnostic'])) is None


def test_new_backend_must_implement_full_explicit_contract():
    class Incomplete(backends.Backend):
        name='fixture'
    with pytest.raises(TypeError):Incomplete()
    assert issubclass(backends.Codex,backends.Backend)
    assert issubclass(backends.Protocol,backends.Backend)


def test_required_window_capability_is_refused_before_native_submission(tmp_path):
    from scidiscovery.research_loop.native_usage import MetadataUnavailable
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    assert adapter.observation_capability('context')['status']=='supported'
    assert adapter.observation_capability('compactions')['status']=='unsupported'
    meter=adapter.meter(tmp_path,tmp_path)
    with pytest.raises(MetadataUnavailable,match='compaction capability'):
        adapter.configure_observation(meter,tmp_path,0,None,adapter.initial_notice(None),required=True)
    assert meter.snapshot()['context']==dict(status='unavailable')


def test_neutral_native_call_metadata_deduplicates_without_billing_again(tmp_path):
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    meter=adapter.meter(tmp_path,tmp_path)
    adapter.configure_observation(meter,tmp_path,0,None,adapter.initial_notice(None),required=False)
    event=adapter.event(dict(type='native_call',call_id='request-one',status='completed',
        input='Private body',output='Private body'))
    adapter.observe(meter,event);adapter.observe(meter,event)
    observation=adapter.snapshot_observation(meter)
    assert observation['calls']==dict(completed=1,failed=0,cancelled=0)
    assert observation['tokens']==dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)
    assert 'Private body' not in json.dumps(event)


def test_exec_argv_translation_preserves_frozen_native_configs(tmp_path):
    settings=dict(native_launcher_argv=['codex'],native_options=dict(workspace='workspace-write',network=False,
        web='disabled',subagents=False))
    adapter=backends.Codex(settings)
    argv=adapter.launch(dict(model='fixture',reasoning_effort='high',service_tier='priority'),tmp_path,
        tmp_path/'result',tmp_path/'schema','Original developer instructions')
    d=rpc.invocation(argv)
    assert d['config']['developer_instructions']=='Original developer instructions'
    assert d['config']['sandbox_workspace_write']['network_access'] is False
    assert d['config']['features']['multi_agent'] is False
    assert d['ignore_user_config'] is True
    assert '--ignore-user-config' not in d['command']
    assert d['model']=='fixture'
    with pytest.raises(ValueError,match='Unsupported'):rpc.invocation([*argv[:-1],'--unknown',argv[-1]])


@pytest.mark.parametrize('repair',[False,True])
def test_experiment_approval_is_scoped_to_the_registered_tool(tmp_path,repair):
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=dict(
        workspace='workspace-write',network=False,web='disabled',subagents=False)))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'result',tmp_path/'schema','Frozen role')
    args=(backend.output_repair_experiment_tool(args) if repair else
        backend.experiment_tool_path(args,'/task/bin',launcher='/task/bin/exp'))
    d=rpc.invocation(args)
    server=d['config']['mcp_servers']['scid_experiment']
    assert server['tools']==dict(exp=dict(approval_mode='approve'),shell=dict(approval_mode='approve'))
    assert '--output-repair' in server['args'] if repair else '--launcher' in server['args']
    assert d['config']['approval_policy']=='never'
    assert rpc.Transport(d,emit=None,send=None)._thread_params()['approvalPolicy']=='never'

    args[2:2]=['-c','mcp_servers.scid_experiment.tools.exp.approval_mode="approve"',
        '-c','mcp_servers.scid_experiment_extra.enabled=false']
    metadata=backend.hook_inventory_args(args,tmp_path)
    assert all(not value.startswith(('mcp_servers.scid_experiment=','mcp_servers.scid_experiment.')) for value in metadata)
    assert 'mcp_servers.scid_experiment_extra.enabled=false' in metadata and 'approval_policy="never"' in metadata


@pytest.mark.parametrize('resumed',[None,'original-thread'])
@pytest.mark.parametrize('qualified',[False,True])
def test_only_qualified_hook_bypass_is_forwarded_to_native_thread_config(tmp_path,resumed,qualified):
    d=declaration(tmp_path,resumed=resumed);d['trusted_hook_bypass']=qualified
    transport=rpc.Transport(d,emit=lambda value:None,send=lambda value:None)
    params=transport._thread_params()
    if qualified:assert params['config']==dict(bypass_hook_trust=True)
    else:assert 'config' not in params
    assert params.get('threadId')==resumed
    if resumed:assert params['excludeTurns'] is True


@pytest.mark.parametrize('route,delta',[
    ('output_repair','repair-scope'),('work_repair','repair-scope'),
    ('execution_wake','wake-receipt'),('automatic_recovery','previous_consumed_observed_tokens'),
    ('operator_resume','Operator explicitly continued'),('fragment','follow stage_response'),
    ('worker_continuation','inputs/parents/002/conclusion.json'),('author_closeout','Author-only closeout')])
def test_codex_same_thread_role_bytes_and_current_turn_scope(tmp_path,route,delta):
    from scidiscovery.research_loop import contracts as c,native
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=dict(
        workspace='workspace-write',network=False,web='disabled',subagents=False)))
    def requests(step,intent,**context):
        work=tmp_path/f'{step:03d}'
        job=dict(role='W',step=step,advisory_scope_version=1,research_strategy_version=3,optional_worker_summary=True,
            native_role_instruction='Frozen W role',goal_text='Assigned objective',
            global_materials=[dict(path='inputs/global/goal.md')],history=dict(view=dict(
                implementation_options=[dict(id=f'I{step:03d}')])))
        task=dict(c.response_instructions(job),**{'global':dict(objective='inputs/global/goal.md')})
        prompt,instruction,schema=native.render_scientific_request(job,task,intent,backend_name='codex',
            instruction_transport=backend.instruction_transport,**context)
        schema_path=tmp_path/'schema.json'
        schema_path.write_text(json.dumps(schema))
        args=backend.launch(dict(model='fixture'),work,work/'result',schema_path,instruction)
        if intent:args,_=backend.resume(args,dict(model='fixture'),work,work/'result',schema_path,dict(thread_id='thread-one'))
        declaration=rpc.invocation(args)
        assert declaration['config']['developer_instructions']==instruction
        assert declaration['command'].count('developer_instructions='+json.dumps(instruction))==1
        sent=[]
        transport=rpc.Transport(declaration,emit=lambda event:None,send=sent.append)
        transport.receive(dict(id=1,result={}),prompt)
        transport.receive(started(declaration),prompt)
        _,thread,turn=sent
        assert thread['method']==('thread/resume' if intent else 'thread/start')
        assert thread['params']['cwd']==str(work) and thread['params']['approvalPolicy']=='never'
        assert thread['params']['developerInstructions']==instruction
        assert turn['method']=='turn/start' and turn['params']['input']==[dict(type='text',text=prompt)]
        return instruction,prompt

    original,first=requests(1,{})
    assert 'w001.' in first and 'I001' in first and 'research_memory' in first
    assert 'w001.' not in original and 'I001' not in original
    intent=dict(context_mode='same_context',continuation_kind=route)
    context={}
    if route in ('output_repair','work_repair'):intent[route]=dict(code='layout',diagnostic=delta)
    if route=='execution_wake':intent[route]=dict(call_id='original');context['wake_results']=dict(id=delta)
    if route=='automatic_recovery':context['remaining']=dict(previous_consumed_observed_tokens=123)
    if route=='worker_continuation':intent[route]=dict(mode='resume_requested',requester_step=1,advice_step=2)
    if route=='author_closeout':context['author']=dict(facts='work/author-facts.json',limits={})
    resumed,prompt=requests(3 if route=='worker_continuation' else 1,intent,**context)
    assert resumed==original and delta in prompt
    assert 'Assigned objective' not in prompt and 'Frozen W role' not in prompt
    # Missing predecessor calibration can resend the stage menu, which names
    # research_memory. Its standing instructions stay in the developer prefix.
    assert c.RESEARCH_MEMORY_RULE not in prompt and c.RESEARCH_MEMORY_RULE in resumed
    if route=='worker_continuation':
        assert 'w003.' in prompt and 'I003' in prompt and 'w001.' not in prompt and 'I001' not in prompt
    if route=='author_closeout':assert 'stage_intent:decision' in prompt and 'stage_intent:continue' not in prompt


def terminal_receipt(text):
    data=text.encode()
    meter=dict(input_tokens=10,cached_input_tokens=0,output_tokens=2)
    facts=dict(version=1,source='native_owner_v1',
        failures=[dict(category='temporary',event_type='error',retry_after_seconds=None,not_accepted=False)],
        completed_before=1,terminal=meter,thread='thread-one',activity=True,ambiguous=False,
        final=dict(sha256=hashlib.sha256(data).hexdigest(),size_bytes=len(data)))
    outcome=dict(native_backend='codex',stop_reason='native_failure_event',returncode=0,native_started=True,
        cleanup='observed_group_cleaned',terminal_observed=True,thread_id='thread-one',native_activity_observed=True,
        metering=dict(tokens=meter,live_reason=None),terminal_evidence=facts)
    return outcome,meter


def test_terminal_reconciliation_uses_small_owner_receipt_and_exact_final_bytes(tmp_path):
    from scidiscovery.research_loop import contracts
    text='{"summary":"Original science"}'
    outcome,meter=terminal_receipt(text)
    (tmp_path/'native-outcome.json').write_text(json.dumps(outcome))
    (tmp_path/'usage.json').write_text(json.dumps(meter))
    output=tmp_path/'science-output.json';output.write_text(text)
    assert not (tmp_path/'native.jsonl').exists()
    assert contracts.native_outcome(tmp_path)['stop_reason'] is None
    output.write_text(text+'changed')
    assert contracts.native_outcome(tmp_path)['stop_reason']=='native_failure_event'
    assert json.loads((tmp_path/'native-outcome.json').read_text())==outcome


def test_terminal_reconciliation_consumer_never_opens_originals(tmp_path,monkeypatch):
    from scidiscovery.research_loop import contracts
    outcome,meter=terminal_receipt('Original science')
    final=outcome['terminal_evidence']['final']
    evidence=dict(facts=outcome['terminal_evidence'],outputs=[final])
    monkeypatch.setattr('builtins.open',lambda *args,**kwargs:pytest.fail('Pure reconciliation opened a file'))
    assert contracts._native_outcome(tmp_path,outcome,meter=meter,terminal_evidence=evidence)['stop_reason'] is None
    assert contracts._native_outcome(tmp_path,outcome,meter=meter)['stop_reason']=='native_failure_event'


def test_legacy_terminal_projection_never_decodes_opaque_tool_body(tmp_path,monkeypatch):
    outcome,meter=terminal_receipt('Original science')
    outcome.pop('terminal_evidence')
    rows=[dict(type='thread.started',thread_id='thread-one'),
        dict(type='error',error=dict(code='rate_limit_exceeded',status=429)),
        dict(type='item.completed',item=dict(type='mcp_tool_call',arguments='SECRET_BODY',result='SECRET_BODY')),
        dict(type='item.completed',item=dict(type='agent_message',text='Original science')),
        dict(type='turn.completed',usage=meter)]
    (tmp_path/'native.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))
    (tmp_path/'science-output.json').write_text('Original science')
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_BODY' not in value if isinstance(value,bytes) else 'SECRET_BODY' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    evidence=backends.Codex.acquire_terminal_evidence(tmp_path,outcome)
    assert evidence is not None
    assert evidence['facts']['terminal']==meter
    assert evidence['facts']['final']==evidence['outputs'][0]


def test_large_genuine_final_is_streamed_exactly_and_never_reuses_earlier_text(tmp_path):
    transport,d,events,sent=ready(tmp_path)
    transport.receive(dict(method='item/completed',params=dict(threadId=transport.thread,turnId=transport.turn,
        item=dict(type='agentMessage',id='earlier',text='Earlier final',phase='final_answer'))),'Private prompt')
    text=json.dumps(dict(summary=('Large α U0001f642 \\"\n'*20000),limitations=[]),ensure_ascii=False)
    row=dict(method='item/completed',params=dict(threadId=transport.thread,turnId=transport.turn,
        item=dict(type='agentMessage',id='final-large',text=text,phase='final_answer')))
    terminal=dict(method='turn/completed',params=dict(threadId=transport.thread,
        turn=dict(id=transport.turn,items=[],status='completed')))
    original=(json.dumps(row,ensure_ascii=True)+'\n'+json.dumps(terminal)+'\n').encode()
    try:
        for message in rpc.native_lines(io.BytesIO(original)):transport.receive(message,'Private prompt')
        assert d['pending'].read_bytes()==text.encode('utf-8')
        final_event=next(event for event in reversed(events) if event.get('item',{}).get('native_final'))
        assert final_event['item']['text_truncated'] is True
        assert backends.Codex.terminal_message(None,final_event) is None
        binding=backends.Codex.terminal_binding(None,final_event)
        assert binding==dict(sha256=hashlib.sha256(text.encode()).hexdigest(),size_bytes=len(text.encode()))
        assert max(len(json.dumps(event)) for event in events)<rpc.MAX_EVENT
    finally:transport.close()


def test_large_opaque_native_event_is_discarded_without_json_decode_and_keeps_terminal(monkeypatch):
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_BODY' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_BODY' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    opaque=(b'{"method":"item/completed","params":{"item":{"type":"mcpToolCall","arguments":"'
        +b'SECRET_BODY'*500000+b'"}}}\n')
    terminal=b'{"method":"turn/completed","params":{"threadId":"thread-one","turn":{"id":"turn-one","items":[],"status":"completed"}}}\n'
    messages=list(rpc.native_lines(io.BytesIO(opaque+terminal)))
    assert len(messages)==1 and messages[0]['method']=='turn/completed'


def test_nested_agent_tag_in_tool_arguments_cannot_select_the_tool_body(monkeypatch):
    monkeypatch.setattr(rpc,'assistant_message',lambda *args:pytest.fail('Tool body entered assistant parser'))
    monkeypatch.setattr(rpc.json,'loads',lambda *args:pytest.fail('Tool body entered JSON decoder'))
    row=b'{"method":"item/completed","params":{"item":{"type":"mcpToolCall","arguments":{"item":{"type":"agentMessage","text":"SECRET_BODY"}}}}}\n'
    assert list(rpc.native_lines(io.BytesIO(row)))==[]


def test_entire_large_final_is_hashed_without_original_file_quota(tmp_path):
    from scidiscovery.research_loop import contracts
    text='Complete original science\n'*20000
    outcome,meter=terminal_receipt(text)
    (tmp_path/'native-outcome.json').write_text(json.dumps(outcome))
    (tmp_path/'usage.json').write_text(json.dumps(meter))
    output=tmp_path/'science-output.json';output.write_text(text)
    assert contracts.native_outcome(tmp_path)['stop_reason'] is None
    with output.open('ab') as stream:stream.write(b'Tampered after the first 64 KiB')
    assert contracts.native_outcome(tmp_path)['stop_reason']=='native_failure_event'


def test_legacy_stream_has_no_total_size_quota_and_skips_large_opaque_body(tmp_path,monkeypatch):
    outcome,meter=terminal_receipt('Original science');outcome.pop('terminal_evidence')
    rows=[dict(type='thread.started',thread_id='thread-one'),
        dict(type='error',error=dict(code='rate_limit_exceeded',status=429))]
    with (tmp_path/'native.jsonl').open('wb') as stream:
        for row in rows:stream.write((json.dumps(row)+'\n').encode())
        stream.write(b'{"type":"item.completed","item":{"type":"mcp_tool_call","arguments":"')
        for _ in range(80):stream.write(b'SECRET_BODY'*8192)
        stream.write(b'"}}\n')
        for row in [dict(type='item.completed',item=dict(type='agent_message',text='Original science')),
                    dict(type='turn.completed',usage=meter)]:stream.write((json.dumps(row)+'\n').encode())
    (tmp_path/'science-output.json').write_text('Original science')
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_BODY' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_BODY' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    evidence=backends.Codex.acquire_terminal_evidence(tmp_path,outcome)
    assert evidence['facts']['terminal']==meter
    assert backends.Codex.reconcile_terminal(outcome,meter=meter,evidence=evidence,original_record=tmp_path)['stop_reason'] is None


def live_context_meter(tmp_path):
    from scidiscovery.research_loop import budget_notice
    from scidiscovery.research_loop.native_usage import SessionUsage
    (tmp_path/'work').mkdir()
    path=budget_notice.start_metadata(tmp_path,0)
    value=json.loads(path.read_text())
    value.update(session_id='thread-one',acknowledged=1,calls=dict(completed=1,failed=0,cancelled=0),
        tokens=dict(input_tokens=10,cached_input_tokens=0,output_tokens=2),reported_calls=1)
    path.write_text(json.dumps(value))
    meter=SessionUsage(tmp_path/'home',tmp_path)
    meter.configure(path,0,available=True);meter.bind_thread('thread-one');meter.bind_turn('turn-one');meter.poll()
    sample=dict(status='last_reported',total_tokens=90,model_context_window=100,observed_at=time.time(),
        thread_id='thread-one',turn_id='turn-one',current_window=True)
    meter.observe_context(sample)
    assert meter.snapshot()['context']['current_window'] is True
    return meter,path,value,sample


def test_pending_metadata_invalidates_context_until_a_new_qualified_sample(tmp_path):
    meter,path,value,sample=live_context_meter(tmp_path)
    value.update(pending=True,pending_started_at=time.monotonic());path.write_text(json.dumps(value))
    assert meter.poll()['context']==dict(status='unavailable')
    meter.observe_context(sample)
    assert meter.snapshot()['context']==dict(status='unavailable')
    value.update(pending=False,pending_started_at=None,acknowledged=2);path.write_text(json.dumps(value))
    assert meter.poll()['context']==dict(status='unavailable')
    meter.observe_context(sample)
    assert meter.snapshot()['context']==dict(status='unavailable')
    meter.observe_context(dict(sample,observed_at=time.time(),total_tokens=40))
    assert meter.snapshot()['context']['total_tokens']==40


@pytest.mark.parametrize('fault',['bad_projection','missing_file','binding_changed'])
def test_failed_metadata_cannot_keep_or_restore_stale_current_window(tmp_path,fault):
    meter,path,value,sample=live_context_meter(tmp_path)
    if fault=='missing_file':path.unlink()
    elif fault=='binding_changed':
        value['session_id']='foreign-thread';path.write_text(json.dumps(value))
    else:
        value['fault']='native_metadata_event_invalid';path.write_text(json.dumps(value))
    assert meter.poll()['context']==dict(status='unavailable')
    meter.observe_context(sample)
    assert meter.snapshot()['context']==dict(status='unavailable')


def test_fast_completed_compaction_receipt_rejects_queued_precompaction_sample(tmp_path):
    meter,path,value,sample=live_context_meter(tmp_path)
    value.update(compactions=1,acknowledged=2);path.write_text(json.dumps(value))
    adapter=backends.Codex(dict(native_launcher_argv=['codex'],native_options={}))
    # No pending receipt was ever polled. The context event was queued before
    # the independently observed completed compaction receipt.
    adapter.observe(meter,dict(context=sample))
    assert meter.snapshot()['context']==dict(status='unavailable')
    meter.observe_context(dict(sample,total_tokens=30,observed_at=time.time()))
    assert meter.snapshot()['context']['total_tokens']==30


def test_explicit_compaction_event_rejects_same_thread_turn_queued_old_sample(tmp_path):
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    meter=adapter.meter(tmp_path,tmp_path);meter.bind_thread('thread-one');meter.bind_turn('turn-one')
    sample=dict(status='last_reported',total_tokens=90,model_context_window=100,observed_at=time.time(),
        thread_id='thread-one',turn_id='turn-one',current_window=True)
    adapter.observe(meter,dict(context=sample));adapter.observe(meter,dict(compaction=True))
    adapter.observe(meter,dict(context=sample))
    assert meter.snapshot()['context']==dict(status='unavailable')


def test_canonical_observer_skips_huge_tools_but_keeps_full_result_usage_and_late_activity(tmp_path,monkeypatch):
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    source=tmp_path/'native.jsonl'
    decoder=adapter.event_selector(source=source);original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_OPAQUE' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_OPAQUE' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    meter=dict(input_tokens=17,cached_input_tokens=5,output_tokens=3)
    result=dict(summary='Complete scientific payload '*10000,limitations=['Mechanical fixture'])
    tool=b'{"type":"tool","tool":"fixture","status":"completed","input":"'+b'SECRET_OPAQUE'*100000+b'","output":"SECRET_OPAQUE"}\n'
    payload=(tool+(json.dumps(dict(type='usage',usage=meter))+'\n').encode()
        +(json.dumps(dict(type='result',result=result))+'\n').encode()
        +(json.dumps(dict(type='completed',usage=meter))+'\n').encode()+tool)
    source.write_bytes(payload)
    events=[]
    for offset in range(0,len(payload),65536):events.extend(decoder.feed(payload[offset:offset+65536]))
    events.extend(decoder.feed(b'',final=True))
    assert [event['type'] for event in events]==['tool','usage','result','completed','tool']
    assert events[0]==dict(type='tool') and events[-1]==dict(type='tool')
    assert events[2]['result']==result
    assert adapter.event(events[1])['live_usage']==meter
    assert adapter.event(events[3])==dict(completed=True,usage=meter)
    # The completion guard keeps activity after completion visible; the
    # separate tool fact survives without decoding the opaque body.
    assert adapter.event(events[-1])==dict(activity=True,tool_action=True)
    observation=adapter.meter(tmp_path,tmp_path)
    adapter.observe(observation,adapter.event(events[1]))
    assert adapter.snapshot_observation(observation)['tokens']==meter


def test_canonical_tiny_metadata_skips_undeclared_bodies_before_decoding(tmp_path,monkeypatch):
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_OPAQUE' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_OPAQUE' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    line=b'{"type":"usage","input":{"body":"SECRET_OPAQUE"},"usage":{"input_tokens":17,"cached_input_tokens":5,"output_tokens":3},"output":"SECRET_OPAQUE"}\n'
    source=tmp_path/'native.jsonl';source.write_bytes(line)
    assert backends.CanonicalEvents(source).feed(line)==[dict(type='usage',usage=dict(input_tokens=17,cached_input_tokens=5,output_tokens=3))]


def test_canonical_type_last_uses_exact_published_source_without_buffering_opaque_prefix(tmp_path,monkeypatch):
    adapter=backends.Protocol(dict(native_launcher_argv=['fixture']))
    source=tmp_path/'native.jsonl';decoder=adapter.event_selector(source=source)
    science=dict(summary='Full {scientific} "result" α '*20000,limitations=[])
    meter=dict(input_tokens=17,cached_input_tokens=5,output_tokens=3)
    tool=(json.dumps(dict(input='SECRET_OPAQUE'*100000,output='SECRET_OPAQUE',type='tool'))+'\n').encode()
    rows=[dict(result=science,type='result'),dict(usage=meter,type='usage'),dict(usage=meter,type='completed')]
    payload=(tool+b''.join((json.dumps(row)+'\n').encode() for row in rows)+tool
        +b'{"payload":"SECRET_OPAQUE","type":"unknown.event"}\n'
        +b'{"type":"usage","usage": BAD}\n  \n')
    source.write_bytes(payload)
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_OPAQUE' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_OPAQUE' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    events=[]
    for offset in range(0,len(payload),4096):events.extend(decoder.feed(payload[offset:offset+4096]))
    events.extend(decoder.feed(b'',final=True))
    assert [event['type'] for event in events]==['tool','result','usage','completed','tool','opaque.activity','opaque.activity']
    assert events[1]['result']==science
    assert adapter.event(events[2])['live_usage']==meter
    assert adapter.event(events[3])['usage']==meter
    assert adapter.event(events[4])==dict(activity=True,tool_action=True)
    assert all(adapter.event(event)==dict(activity=True) for event in events[5:])


def test_type_last_tool_never_reopens_its_body_from_published_source(tmp_path,monkeypatch):
    source=tmp_path/'native.jsonl'
    payload=(json.dumps(dict(input='SECRET_OPAQUE'*100000,type='tool'))+'\n').encode()
    source.write_bytes(payload);decoder=backends.CanonicalEvents(source)
    monkeypatch.setattr(decoder,'_original_line',lambda *args:pytest.fail('Opaque tool original was loaded'))
    events=[]
    for offset in range(0,len(payload),4096):events.extend(decoder.feed(payload[offset:offset+4096]))
    assert events==[dict(type='tool')]


@pytest.mark.parametrize('later_type',['completed','tool'])
def test_scientific_result_discriminator_cannot_be_replaced_by_duplicate_root_type(tmp_path,monkeypatch,later_type):
    source=tmp_path/'native.jsonl'
    payload=(b'{"type":"result","result":{"summary":"Candidate"},"input":"'
        +b'SECRET_OPAQUE'*100000+b'","type":'+json.dumps(later_type).encode()+b'}\n')
    source.write_bytes(payload);decoder=backends.CanonicalEvents(source)
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_OPAQUE' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_OPAQUE' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    monkeypatch.setattr(decoder,'_original_line',lambda *args:pytest.fail('Ambiguous result original was decoded'))
    events=[]
    for offset in range(0,len(payload),4096):events.extend(decoder.feed(payload[offset:offset+4096]))
    assert events==[dict(type='opaque.activity')]


@pytest.mark.parametrize('payload',[
    b'{"type":"unknown.event","input":"SECRET_OPAQUE"}\n',
    b'not JSON SECRET_OPAQUE\n',
    b'{"type":"turn.failed","error": BAD}\n'])
def test_legacy_unknown_or_malformed_rows_emit_only_opaque_activity(payload,monkeypatch):
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'SECRET_OPAQUE' not in value if isinstance(value,(bytes,bytearray)) else 'SECRET_OPAQUE' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(backends.json,'loads',guarded)
    events=backends.CodexEvents().feed(payload)
    assert events==[dict(type='opaque.activity')]
    assert backends.Codex.event(None,events[0])==dict(activity=True)
    assert backends.Codex.format_observation(None,events[0])=='activity'


@pytest.mark.parametrize('item_type,delta_method', [
    ('commandExecution', 'item/commandExecution/outputDelta'),
    ('reasoning', 'item/reasoning/textDelta'),
    ('agentMessage', 'item/agentMessage/delta'),
    ('mcpToolCall', None),
])
def test_owned_progress_is_compact_bound_and_never_decodes_private_bodies(
        tmp_path, monkeypatch, item_type, delta_method):
    transport, declaration, events, sent = ready(tmp_path)
    original = json.loads
    def guarded(value, *args, **kwargs):
        assert b'SECRET_PROGRESS_BODY' not in value if isinstance(value, (bytes, bytearray)) else 'SECRET_PROGRESS_BODY' not in value
        return original(value, *args, **kwargs)
    monkeypatch.setattr(rpc.json, 'loads', guarded)
    def item(method, status):
        return dict(method=method, params=dict(threadId=transport.thread, turnId=transport.turn,
            item=dict(type=item_type, id='item-one', status=status,
                arguments='SECRET_PROGRESS_BODY' * 10000, summary=['SECRET_PROGRESS_BODY'])))
    rows = [item('item/started', 'inProgress')]
    if delta_method:
        rows.append(dict(method=delta_method, params=dict(threadId=transport.thread,
            turnId=transport.turn, itemId='item-one', delta='SECRET_PROGRESS_BODY' * 10000)))
    if item_type != 'agentMessage': rows.append(item('item/completed', 'completed'))
    for row in rows:
        for selected in rpc.native_lines(io.BytesIO((json.dumps(row) + '\n').encode())):
            transport.receive(selected, 'Private prompt')
    progress = [event for event in events if event['type'] == 'native.progress']
    expected = ['started', *(['progress'] if delta_method else []),
        *(['completed'] if item_type != 'agentMessage' else [])]
    assert [event['progress']['state'] for event in progress] == expected
    phase = 'tool' if item_type in {'commandExecution', 'mcpToolCall'} else 'model'
    selector = backends.CodexEvents()
    for event in progress:
        projected = selector.feed((json.dumps(event) + '\n').encode())
        assert backends.Codex.event(None, projected[0]) == dict(activity=True,
            progress=dict(phase=phase, state=event['progress']['state'], thread_id=transport.thread,
                turn_id=transport.turn, item_id='item-one'))
        assert len(json.dumps(event)) < 512
    assert not transport.finished and not declaration['pending'].exists()
    assert [entry['method'] for entry in sent].count('turn/start') == 1


def test_optional_progress_rejects_foreign_unmatched_and_invalid_tool_lifecycles(tmp_path):
    transport, declaration, events, sent = ready(tmp_path)
    def receive(method, *, thread='thread-one', turn='turn-one', status='inProgress', item_id='tool-one'):
        transport.receive(dict(method=method, params=dict(threadId=thread, turnId=turn,
            itemId=item_id, item=dict(type='commandExecution', id=item_id, status=status))), 'Private prompt')
    receive('item/completed', status='completed')
    receive('item/commandExecution/outputDelta')
    receive('item/started', thread='foreign')
    receive('item/started', turn='foreign')
    receive('item/started', status='unknown')
    receive('item/started', item_id='/private/tool')
    assert not any(event['type'] == 'native.progress' for event in events)
    receive('item/started')
    receive('item/started')
    receive('item/completed', status='unknown')
    receive('item/completed', status='completed')
    receive('item/commandExecution/outputDelta')
    assert [event['progress']['state'] for event in events if event['type'] == 'native.progress'] == ['started', 'completed']
    assert not transport.finished and not declaration['pending'].exists()
    assert backends.Codex.event(None, dict(type='native.progress', progress=dict(phase='tool', state='started'))) == dict(progress_limited=True)


@pytest.mark.parametrize('bad_metadata', [b'"status":[]', b'"status":"' + b'x'*300 + b'"',
    b'"status":invalid', b'"id":{"unexpected":true}'])
@pytest.mark.parametrize('padding', [100, 100000])
def test_optional_invalid_progress_drains_only_its_lf_frame_and_preserves_final(
        tmp_path, monkeypatch, bad_metadata, padding):
    transport, declaration, events, sent = ready(tmp_path)
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'PRIVATE_BODY' not in value if isinstance(value,(bytes,bytearray)) else 'PRIVATE_BODY' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    transport.receive(dict(method='item/started',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(type='commandExecution',id='observed-tool',status='inProgress'))),'Private prompt')
    invalid=(b'{"method":"item/started","params":{"threadId":"thread-one","turnId":"turn-one",'
        b'"item":{"type":"commandExecution",'+bad_metadata+b',"opaque":"'+b'PRIVATE_BODY'*padding+b'"}}}\n')
    final=dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(type='agentMessage',id='final-one',phase='final_answer',text='Exact final')))
    terminal=dict(method='turn/completed',params=dict(threadId='thread-one',
        turn=dict(id='turn-one',status='completed',items=[])))
    wire=invalid+(json.dumps(final)+'\n'+json.dumps(terminal)+'\n').encode()
    for value in rpc.native_lines(io.BytesIO(wire)):transport.receive(value,'Private prompt')
    assert transport.finished and transport.completed
    assert declaration['pending'].read_text()=='Exact final'
    assert any(event['type']=='native.progress_limited' for event in events)
    assert [entry['method'] for entry in sent].count('turn/start')==1


@pytest.mark.parametrize('item_type',[None,False,[],'futureItem'])
def test_matching_tool_completion_with_unusable_type_limits_open_tracking(tmp_path,item_type):
    transport,_,events,_=ready(tmp_path)
    transport.receive(dict(method='item/started',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(type='commandExecution',id='tool-one',status='inProgress'))),'Private prompt')
    item=dict(id='tool-one',status='completed')
    if item_type is not None:item['type']=item_type
    row=dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',item=item))
    for value in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
        transport.receive(value,'Private prompt')
    assert transport.progress_items=={}
    assert events[-1]==dict(type='native.progress_limited')
    assert [event['progress']['state'] for event in events if event['type']=='native.progress']==['started']


def test_unbound_optional_progress_loss_does_not_publish_coverage_marker(tmp_path):
    transport,_,events,_=ready(tmp_path)
    row=b'{"method":"item/started","params":{"item":{"type":[]}}}\n'
    for value in rpc.native_lines(io.BytesIO(row)):transport.receive(value,'Private prompt')
    assert not any(event['type']=='native.progress_limited' for event in events)


def test_optional_completion_projects_metadata_after_oversize_opaque_fields(tmp_path,monkeypatch):
    transport, _, events, _ = ready(tmp_path)
    original=json.loads
    def guarded(value,*args,**kwargs):
        assert b'PRIVATE_BODY' not in value if isinstance(value,(bytes,bytearray)) else 'PRIVATE_BODY' not in value
        return original(value,*args,**kwargs)
    monkeypatch.setattr(rpc.json,'loads',guarded)
    rows=[dict(method='item/started',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(arguments='PRIVATE_BODY'*10000,status='inProgress',id='tool-one',type='mcpToolCall'))),
        dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(result=dict(content='PRIVATE_BODY'*10000),status='futureStatus',id='tool-one',type='mcpToolCall')))]
    for value in rpc.native_lines(io.BytesIO(''.join(json.dumps(row)+'\n' for row in rows).encode())):
        transport.receive(value,'Private prompt')
    assert [event['progress']['state'] for event in events if event['type']=='native.progress']==['started','completed']
    assert transport.progress_items=={} and not transport.finished


def test_reordered_assistant_after_opaque_fields_keeps_strict_final_spool(tmp_path):
    transport,declaration,_,_=ready(tmp_path)
    rows=[dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(opaque='PRIVATE_BODY'*10000,id='final-one',type='agentMessage',text='Exact final',phase='final_answer'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))]
    for value in rpc.native_lines(io.BytesIO(''.join(json.dumps(row)+'\n' for row in rows).encode())):
        transport.receive(value,'Private prompt')
    assert transport.completed and declaration['pending'].read_text()=='Exact final'
    invalid=dict(rows[0],params=dict(rows[0]['params'],item=dict(rows[0]['params']['item'],text=[])))
    with pytest.raises(ValueError,match='text must be a string'):
        list(rpc.native_lines(io.BytesIO((json.dumps(invalid)+'\n').encode())))


@pytest.mark.parametrize('item_id',[None,'observed-tool'])
def test_wire_compaction_without_id_and_with_tracked_id_remains_authoritative(tmp_path,item_id):
    transport,_,events,_=ready(tmp_path)
    transport.receive(dict(method='item/started',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(type='commandExecution',id='observed-tool',status='inProgress'))),'Private prompt')
    item=dict(type='contextCompaction')
    if item_id is not None:item['id']=item_id
    row=dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',item=item))
    for selected in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
        transport.receive(selected,'Private prompt')
    assert events[-1]==dict(type='context.compacted')
    assert not any(event['type']=='native.progress_limited' for event in events)
    assert [event['progress']['state'] for event in events if event['type']=='native.progress']==['started']
    transport.close()


@pytest.mark.parametrize('field,value,error',[
    ('threadId','foreign-thread','thread changed'),
    ('turnId','foreign-turn','turn changed'),
    ('turnId',None,'identity unavailable'),
    ('threadId',{},'metadata must be scalar')])
def test_wire_compaction_without_id_keeps_strict_control_identity(tmp_path,field,value,error):
    transport,_,events,_=ready(tmp_path)
    params=dict(threadId='thread-one',turnId='turn-one',item=dict(type='contextCompaction'))
    params[field]=value
    with pytest.raises(ValueError,match=error):
        for selected in rpc.native_lines(io.BytesIO((json.dumps(dict(method='item/completed',params=params))+'\n').encode())):
            transport.receive(selected,'Private prompt')
    assert not any(event['type']=='context.compacted' for event in events)
    transport.close()


@pytest.mark.parametrize('item_type',['fileChange','userMessage','plan'])
def test_foreign_unsupported_wire_completion_keeps_following_final(tmp_path,item_type):
    transport,declaration,events,_=ready(tmp_path)
    rows=[dict(method='item/completed',params=dict(threadId='foreign-thread',turnId='foreign-turn',
        item=dict(type=item_type,id='unsupported-one',text='PRIVATE_BODY'))),
        dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
            item=dict(type='agentMessage',text='Exact final',phase='final_answer'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))]
    for selected in rpc.native_lines(io.BytesIO(''.join(json.dumps(row)+'\n' for row in rows).encode())):
        transport.receive(selected,'Private prompt')
    assert transport.completed and declaration['pending'].read_bytes()==b'Exact final'
    assert 'PRIVATE_BODY' not in json.dumps(events)


@pytest.mark.parametrize('ensure_ascii',[False,True])
def test_long_assistant_text_before_type_keeps_exact_final_bytes(tmp_path,ensure_ascii):
    transport,declaration,events,_=ready(tmp_path)
    text='Exact α 🙂 \\"\n'*20000
    rows=[dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(text=text,phase='final_answer',id='final-one',type='agentMessage'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))]
    try:
        wire=''.join(json.dumps(row,ensure_ascii=ensure_ascii)+'\n' for row in rows).encode()
        for selected in rpc.native_lines(io.BytesIO(wire)):transport.receive(selected,'Private prompt')
        assert transport.completed and declaration['pending'].read_bytes()==text.encode()
        final=next(event['item'] for event in events if event['type']=='item.completed')
        assert final['text_truncated'] is True
        assert final['final_binding']==dict(sha256=hashlib.sha256(text.encode()).hexdigest(),size_bytes=len(text.encode()))
    finally:transport.close()


@pytest.mark.parametrize('item_type',['mcpToolCall','commandExecution','fileChange'])
def test_nested_fake_agent_tag_before_tool_type_never_decodes_opaque_text(tmp_path,monkeypatch,item_type):
    transport,declaration,events,_=ready(tmp_path)
    decoder_factory=rpc.codecs.getincrementaldecoder
    class GuardedDecoder:
        def __init__(self):self.decoder=decoder_factory('utf-8')()
        def decode(self,data,final=False):
            assert b'OPAQUE_TEST_MARKER' not in data
            return self.decoder.decode(data,final=final)
    monkeypatch.setattr(rpc.codecs,'getincrementaldecoder',lambda encoding:GuardedDecoder)
    write=rpc.AssistantSpool.write
    def guarded_write(self,data):
        assert b'OPAQUE_TEST_MARKER' not in data
        return write(self,data)
    monkeypatch.setattr(rpc.AssistantSpool,'write',guarded_write)
    rows=[dict(method='item/completed',params=dict(threadId='foreign-thread',turnId='foreign-turn',
        item=dict(arguments=dict(item=dict(type='agentMessage')),
            text='OPAQUE_TEST_MARKER'*10000,type=item_type,id='tool-one'))),
        dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
            item=dict(type='agentMessage',text='Exact final',phase='final_answer'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))]
    for selected in rpc.native_lines(io.BytesIO(''.join(json.dumps(row)+'\n' for row in rows).encode())):
        transport.receive(selected,'Private prompt')
    assert transport.completed and declaration['pending'].read_bytes()==b'Exact final'
    assert 'OPAQUE_TEST_MARKER' not in json.dumps(events)
    assert [event['item']['text'] for event in events if event['type']=='item.completed']==['Exact final']


@pytest.mark.parametrize('failure',['create','write','close'])
@pytest.mark.parametrize('item_type',['mcpToolCall','agentMessage'])
def test_deferred_text_storage_errors_are_strict_only_for_confirmed_assistant(
        tmp_path,monkeypatch,failure,item_type):
    transport,declaration,events,_=ready(tmp_path)
    temporary_file=rpc.tempfile.TemporaryFile
    calls=[];raw_streams=[]
    class FaultyRaw:
        def __init__(self):
            self.stream=temporary_file();raw_streams.append(self.stream)
        def __getattr__(self,name):return getattr(self.stream,name)
        def write(self,data):
            if failure=='write':raise OSError(28,'Synthetic deferred storage failure')
            return self.stream.write(data)
        def close(self):
            self.stream.close()
            if failure=='close':raise OSError(5,'Synthetic deferred cleanup failure')
    def temporary(*args,**kwargs):
        calls.append(True)
        if len(calls)==1:
            if failure=='create':raise OSError(28,'Synthetic deferred storage failure')
            return FaultyRaw()
        return temporary_file(*args,**kwargs)
    monkeypatch.setattr(rpc.tempfile,'TemporaryFile',temporary)
    rows=[dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
        item=dict(text='Deferred text'*10000,type=item_type,id='item-one'))),
        dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
            item=dict(type='agentMessage',text='Exact final',phase='final_answer'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))]
    wire=''.join(json.dumps(row)+'\n' for row in rows).encode()
    def receive():
        for selected in rpc.native_lines(io.BytesIO(wire)):transport.receive(selected,'Private prompt')
    try:
        if item_type=='agentMessage' and failure!='close':
            with pytest.raises(OSError,match='Synthetic deferred storage failure'):receive()
            assert not transport.finished and not declaration['pending'].exists()
            assert not any(event['type']=='item.completed' for event in events)
        else:
            receive()
            assert transport.completed and declaration['pending'].read_bytes()==b'Exact final'
        assert all(stream.closed for stream in raw_streams)
    finally:transport.close()


@pytest.mark.parametrize('row',[b'{"type":"native.progress","progress":invalid}\n',
    b'{"type":"native.progress","progress":"'+b'x'*70000+b'"}\n'])
def test_optional_compact_progress_loss_preserves_following_terminal(row):
    events=backends.CodexEvents().feed(row+b'{"type":"turn.completed","native_terminal":true}\n')
    assert events[0]==dict(type='native.progress_limited')
    assert backends.Codex.event(None,events[0])==dict(progress_limited=True)
    assert backends.Codex.event(None,events[1])['completed'] is True
