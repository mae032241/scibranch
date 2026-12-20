"""Mechanical provider transport checks; no model, auth or native-home access."""
import io
import hashlib
import json
import time

import pytest

from scidiscovery.research_loop import backends
from scidiscovery.research_loop import native_app_server as rpc
from scidiscovery.research_loop import native_usage
from scidiscovery.research_loop import native_recovery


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


@pytest.mark.parametrize('requested,wire', [('priority','null'),('default','missing'),('flex','other')])
def test_tier_projection_never_treats_missing_or_nonstandard_tier_as_default(tmp_path,requested,wire):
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


@pytest.mark.parametrize('status,category,action,quota,final_text',[
    ('failed','unknown','retry',False,None),('failed','unknown','retry',True,None),
    ('interrupted','incomplete','continue',False,None),('interrupted','incomplete','continue',True,None),
    ('completed','incomplete','continue',False,None),('completed','incomplete','continue',False,'')])
def test_native_terminal_status_uses_its_finite_recovery_allowance(
        tmp_path,monkeypatch,status,category,action,quota,final_text):
    """The real shim projects a typed terminal before the ordinary arbiter."""
    d=declaration(tmp_path);output=io.StringIO()
    terminal=dict(id='turn-one',status=status,
        error=dict(codexErrorInfo='usageLimitExceeded' if quota else None,
            message='SECRET_NATIVE_BODY',additionalDetails='SECRET_DETAIL'))
    rows=[dict(id=1,result={}),started(d),dict(id=3,result=dict(turn=dict(id='turn-one')))]
    if final_text is not None:
        rows.append(dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
            item=dict(type='agentMessage',id='msg-one',text=final_text,phase='final_answer'))))
    rows.append(dict(method='turn/completed',params=dict(threadId='thread-one',turn=terminal)))
    class Process:
        def __init__(self):
            self.stdin=io.BytesIO()
            self.stdout=io.BytesIO(b''.join((json.dumps(row)+'\n').encode() for row in rows))
        def poll(self):return 0
        def wait(self,timeout):return 0
    process=Process();launches=[]
    monkeypatch.setenv(rpc.INPUT_ENV, '/private/inbox')
    def launch(*args,**kwargs):
        assert rpc.INPUT_ENV not in kwargs['env']
        launches.append(args[0]);return process
    monkeypatch.setattr(rpc,'invocation',lambda argv:d)
    monkeypatch.setattr(rpc.subprocess,'Popen',launch)
    assert rpc.run([],'Private prompt',output=output)==1
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    assert events[-2]['type']=='turn.'+('incomplete' if status=='completed' else status)
    failure=backends.Codex.event(None,events[-2])['failure']
    if status=='completed':assert events[-2]['error']['code']=='final_unavailable'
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


@pytest.mark.parametrize('phase,info',[
    ('notification','rateLimitExceeded'),
    ('notification',dict(httpConnectionFailed=dict(httpStatusCode=429))),
    ('terminal',None),('terminal',dict(other=dict(body='SECRET_OPAQUE_BODY'))),
])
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
    (b'"msg","id":"again"}}}\n','assistant_metadata_duplicated'),
    (b'"bad\\q"}}}\n','assistant_escape_invalid'),
    (b'"unfinished','assistant_string_incomplete'),
])
def test_fixed_projection_failures_reach_transport_with_safe_reason(tmp_path,monkeypatch,tail,code):
    wire=(b'{"method":"item/completed","params":{"threadId":"thread-one","turnId":"turn-one",'
        b'"item":{"type":"agentMessage","id":'+tail)
    _run_diagnostic_fixture(tmp_path,monkeypatch,wire,code,'event_projection')


@pytest.mark.parametrize('wire,code,phase',[
    (b'{"method":"error","params":null}\n','notification_metadata_invalid','native_notification'),
    (b'{"id":1,"result":{},"result":{}}\n','metadata_key_invalid','event_projection'),
    (b'{"id":1,"result":{"thread":{"turns":[1]}}}\n','metadata_history_items_unexpected','event_projection'),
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


def test_dynamic_diagnostic_code_cannot_leak_private_value(tmp_path):
    transport,_,events,_=ready(tmp_path)
    private='SECRET_DYNAMIC_CODE /private/native/binding'
    transport.diagnostic('event_projection',private,error=ValueError(private))
    assert backends.Codex.event(None,events[-1])=={}
    assert native_usage.actionable_stop(dict(technical_diagnostic=events[-1]['diagnostic'])) is None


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
        assert declaration['command'].count('developer_instructions='+json.dumps(instruction, ensure_ascii=False))==1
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
    # A same-size change past 64 KiB must invalidate the original digest.
    text=json.dumps(dict(summary='x' * 65536 + 'A'))
    outcome,meter=terminal_receipt(text)
    (tmp_path/'native-outcome.json').write_text(json.dumps(outcome))
    (tmp_path/'usage.json').write_text(json.dumps(meter))
    output=tmp_path/'science-output.json';output.write_text(text)
    assert not (tmp_path/'native.jsonl').exists()
    assert contracts.native_outcome(tmp_path)['stop_reason'] is None
    output.write_text(text.replace('A', 'B'))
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


@pytest.mark.parametrize('bad_metadata,padding', [
    (b'"status":[]',100), (b'"status":invalid',100000),
])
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


@pytest.mark.parametrize('item_type',[None,'futureItem'])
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


def test_completed_wire_compaction_releases_active_item_and_reenables_stall(tmp_path):
    transport,_,events,sent=ready(tmp_path)
    def compact(method):
        row=dict(method=method,params=dict(threadId=transport.thread,turnId=transport.turn,
            item=dict(type='contextCompaction',id='compact-one')))
        for selected in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
            transport.receive(selected,'Private prompt')
    compact('item/started')
    assert transport.active_compactions=={'compact-one'} and not transport.active_other_items and transport.has_open_tool()
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert not any(request['method']=='turn/interrupt' for request in sent)
    compact('item/completed')
    assert events[-1]==dict(type='context.compacted')
    assert transport.active_compactions==set() and not transport.has_open_tool()
    assert not transport.progress_limited
    assert transport.check_stall(transport.last_progress_at+.16,stall_seconds=.15,grace_seconds=.15)=='interrupt_sent'
    assert sent[-1]['method']=='turn/interrupt'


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


@pytest.mark.parametrize('item_type',['mcpToolCall','fileChange'])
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


@pytest.mark.parametrize('failure,item_type',[('create','mcpToolCall'),('write','agentMessage'),('close','agentMessage')])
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


@pytest.mark.parametrize('mode', ['interrupted', 'unresponsive', 'mcpToolCall',
    'commandExecution', 'progressDropped', 'approval'])
def test_stall_interrupt_and_uncertain_progress_fail_closed(tmp_path, monkeypatch, mode):
    """A local stdio peer exercises the real reader, timeout and child cleanup."""
    import sys
    d=declaration(tmp_path)
    log=tmp_path/'requests.jsonl'
    script='''import json,sys,time
mode,log,thread_response=json.loads(sys.argv[1])
def emit(value):print(json.dumps(value),flush=True)
def receive():
    value=json.loads(sys.stdin.readline())
    with open(log,'a') as stream:stream.write(json.dumps(value)+'\\n')
    return value
assert receive()['method']=='initialize'
emit(dict(id=1,result={}))
assert receive()['method']=='initialized'
assert receive()['method']=='thread/start'
emit(thread_response)
assert receive()['method']=='turn/start'
emit(dict(id=3,result=dict(turn=dict(id='turn-one'))))
params=dict(threadId='thread-one',turnId='turn-one')
if mode in ('interrupted','unresponsive'):
    request=receive()
    assert request==dict(id='interrupt-stall',method='turn/interrupt',params=params)
    if mode=='unresponsive':time.sleep(30)
    else:
        emit(dict(id='interrupt-stall',result={}))
        emit(dict(method='turn/completed',params=dict(threadId='thread-one',
            turn=dict(id='turn-one',status='interrupted'))))
else:
    if mode in ('mcpToolCall','commandExecution'):
        emit(dict(method='item/started',params=dict(params,
            item=dict(id='tool-one',type=mode,status='inProgress',arguments='PRIVATE_TOOL_BODY'))))
    elif mode=='progressDropped':
        emit(dict(method='item/started',params=dict(params,item=dict(id={},type='mcpToolCall'))))
    else:
        emit(dict(id=99,method='item/tool/requestUserInput',params=dict(params,
            questions=[dict(question='PRIVATE_APPROVAL_BODY')])) )
    time.sleep(.45)
    if mode in ('mcpToolCall','commandExecution'):
        emit(dict(method='item/completed',params=dict(params,item=dict(id='tool-one',type=mode,status='completed'))))
    emit(dict(method='item/completed',params=dict(params,
        item=dict(id='final-one',type='agentMessage',phase='final_answer',text='{}'))))
    emit(dict(method='turn/completed',params=dict(threadId='thread-one',
        turn=dict(id='turn-one',status='completed'))))
'''
    d['command']=[sys.executable,'-u','-c',script,json.dumps([mode,str(log),started(d)])]
    monkeypatch.setattr(rpc,'invocation',lambda _:d)
    popen=rpc.subprocess.Popen
    children=[]
    def launch(*args,**kwargs):
        child=popen(*args,**kwargs);children.append(child);return child
    monkeypatch.setattr(rpc.subprocess,'Popen',launch)
    output=io.StringIO()
    before=time.monotonic()
    result=rpc.run([], 'Private prompt', output=output,stall_seconds=.15,stall_grace_seconds=.15)
    assert time.monotonic()-before<5
    assert len(children)==1 and children[0].poll() is not None
    requests=[json.loads(line) for line in log.read_text().splitlines()]
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    stalled=mode in ('interrupted','unresponsive')
    assert result==(1 if stalled else 0)
    assert [request['method'] for request in requests].count('turn/interrupt')==int(stalled)
    if stalled:
        assert events[-1]['error']['code']=='native_turn_stalled'
        assert events[-2]['type']=='transport.diagnostic'
        diagnostic=events[-2]['diagnostic']
        assert diagnostic['code']=='native_turn_stalled'
        assert diagnostic['phase']==('event_stream' if mode=='unresponsive' else 'turn_completion')
        assert diagnostic['original_call_state']==('unknown' if mode=='unresponsive' else 'terminal')
        assert native_usage.transport_diagnostic(diagnostic)['code']=='native_turn_stalled'
        if mode=='interrupted':
            failures=[i for i,event in enumerate(events)
                if event['type'] in {'error','turn.failed','turn.interrupted'}]
            assert failures==[len(events)-1]
            assert events[failures[0]-1]['type']=='transport.diagnostic'
            assert events[failures[0]]['type']=='turn.interrupted'
            assert events[failures[0]]['error']['code']=='native_turn_stalled'
        assert not d['pending'].exists()
    else:
        assert events[-1]['type']=='turn.completed' and d['pending'].read_text()=='{}'
    assert 'PRIVATE_' not in output.getvalue()


@pytest.mark.parametrize('phase',['notification','terminal'])
def test_poisoned_payload_projects_only_allowlisted_failure_code(tmp_path,phase):
    transport,d,events,_=ready(tmp_path)
    detail="Invalid 'input[104].arguments': string too long. PRIVATE_PAYLOAD"
    error=dict(message=json.dumps(dict(status=400,error=dict(type='invalid_request_error',message=detail))))
    message=(dict(method='error',params=dict(threadId=transport.thread,turnId=transport.turn,error=error))
        if phase=='notification' else dict(method='turn/completed',params=dict(threadId=transport.thread,
            turn=dict(id=transport.turn,status='failed',error=error))))
    for selected in rpc.native_lines(io.BytesIO((json.dumps(message)+'\n').encode())):
        transport.receive(selected,'Private prompt')
    assert events[-1]['error']['code']=='native_session_payload_invalid'
    failure=backends.Codex.event(None,events[-1])['failure']
    assert failure['category']=='permanent' and failure['codes']==['native_session_payload_invalid']
    assert detail not in json.dumps(events) and 'PRIVATE_PAYLOAD' not in json.dumps(events)
    assert not d['pending'].exists()


@pytest.mark.parametrize('method,id_first,request_id',[
    ('item/commandExecution/requestApproval',True,2),
    ('item/fileChange/requestApproval',False,'approval-one'),
    ('item/tool/requestUserInput',True,'approval:7'),
    ('item/commandExecution/requestApproval',False,-5),
])
def test_server_requests_keep_only_bounded_control_metadata(tmp_path,method,id_first,request_id):
    transport,_,events,_=ready(tmp_path)
    fields=(dict(id=request_id,method=method) if id_first else dict(method=method,id=request_id))
    message=dict(fields,params=dict(body='PRIVATE_APPROVAL_BODY'))
    wire=(json.dumps(message)+'\n').encode()
    assert rpc.selected_line(wire)
    selected=list(rpc.native_lines(io.BytesIO(wire)))
    assert selected==[dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id))]
    transport.receive(selected[0],'Private prompt')
    assert transport.waiting_for_approval
    assert transport.pending_approvals=={('int' if type(request_id) is int else 'str',request_id)}
    assert transport.check_stall(time.monotonic()+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert 'PRIVATE_APPROVAL_BODY' not in json.dumps(events)
    assert not rpc.selected_line((json.dumps(dict(fields,params=dict(body='X'*rpc.MAX_EVENT)))+'\n').encode())


@pytest.mark.parametrize('id_first',[True,False])
@pytest.mark.parametrize('request_id',[2,'approval-one'])
def test_oversized_approval_request_stays_opaque_and_suppresses_stall(tmp_path,monkeypatch,id_first,request_id):
    transport,_,events,sent=ready(tmp_path)
    method='item/fileChange/requestApproval'
    fields=(dict(id=request_id,method=method) if id_first else dict(method=method,id=request_id))
    wire=(json.dumps(dict(fields,params=dict(body='X'*70000)))+'\n').encode()
    assert len(wire)>rpc.MAX_EVENT
    def forbidden(*args,**kwargs):pytest.fail('Opaque approval body was decoded')
    messages=rpc.native_lines(io.BytesIO(wire+b'{"id":"interrupt-stall","result":{}}\n'))
    with monkeypatch.context() as opaque:
        opaque.setattr(rpc,'metadata_json',forbidden)
        opaque.setattr(rpc.json,'loads',forbidden)
        selected=[next(messages)]
    selected.extend(messages)
    assert selected==[dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id)),
        dict(id='interrupt-stall',result={})]
    for message in selected:transport.receive(message,'Private prompt')
    assert transport.waiting_for_approval
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert not any(request['method']=='turn/interrupt' for request in sent)
    assert not any(event['type']=='native.progress' for event in events)


@pytest.mark.parametrize('item_type',['fileChange','webSearch'])
def test_active_unsupported_item_suppresses_stall_without_public_progress(tmp_path,item_type):
    transport,declaration,events,sent=ready(tmp_path)
    def item(method):
        row=dict(method=method,params=dict(threadId=transport.thread,turnId=transport.turn,
            item=dict(id='other-one',type=item_type,body='PRIVATE_TOOL_BODY'*10000)))
        for selected in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
            transport.receive(selected,'Private prompt')
    item('item/started')
    assert transport.active_other_items=={'other-one'} and transport.has_open_tool()
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert not any(request['method']=='turn/interrupt' for request in sent)
    item('item/completed')
    assert transport.active_other_items==set() and not transport.has_open_tool()
    assert not any(event['type']=='native.progress' for event in events)
    assert 'PRIVATE_TOOL_BODY' not in json.dumps(events)
    transport.receive(dict(method='item/completed',params=dict(threadId=transport.thread,turnId=transport.turn,
        item=dict(type='agentMessage',text='Exact final',phase='final_answer'))),'Private prompt')
    transport.receive(dict(method='turn/completed',params=dict(threadId=transport.thread,
        turn=dict(id=transport.turn,status='completed'))),'Private prompt')
    assert transport.completed and declaration['pending'].read_bytes()==b'Exact final'


@pytest.mark.parametrize('progress_kind',['delta','other_started','steer_accepted',
    'resolved_mismatch','resolved_missing','resolved_invalid'])
def test_id_tracked_approval_survives_unrelated_progress_and_resolution(tmp_path,progress_kind):
    transport,_,_,sent=ready(tmp_path)
    params=dict(threadId=transport.thread,turnId=transport.turn)
    item_type='fileChange' if progress_kind.startswith('other_') else 'reasoning'
    item=dict(id='progress-one',type=item_type)
    if progress_kind in {'item_completed','other_completed','delta'}:
        transport.receive(dict(method='item/started',params=dict(params,item=item)),'Private prompt')
    if progress_kind=='steer_accepted':
        request=dict(input_id='a'*32,payload='Continue.',
            payload_sha256=hashlib.sha256(b'Continue.').hexdigest(),
            binding=dict(channel_id='b'*32,thread=transport.thread,turn=transport.turn))
        transport.queue_input(request)
        acknowledgement=dict(id=sent[-1]['id'],result=dict(turnId=transport.turn))
    elif progress_kind=='turn_accepted':
        transport.stage=3
        acknowledgement=dict(id=3,result=dict(turn=dict(id=transport.turn,items=[],status='inProgress')))
    transport.receive(dict(id='approval-1',method='item/fileChange/requestApproval',params={}), 'Private prompt')
    assert transport.waiting_for_approval
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    transport.receive(dict(method='item/started',params=dict(params,threadId='foreign-thread',item=item)),
        'Private prompt')
    assert transport.waiting_for_approval
    if progress_kind.endswith('_accepted'):
        message=acknowledgement
    elif progress_kind=='turn_started':
        message=dict(method='turn/started',params=dict(threadId=transport.thread,
            turn=dict(id=transport.turn,items=[],status='inProgress')))
    elif progress_kind=='token_usage':
        message=dict(method='thread/tokenUsage/updated',params=dict(params,
            tokenUsage=dict(last=dict(totalTokens=42),modelContextWindow=100)))
    elif progress_kind.startswith('resolved_'):
        resolved=dict(threadId=transport.thread)
        if progress_kind=='resolved_mismatch':resolved['requestId']='different-approval'
        elif progress_kind=='resolved_invalid':resolved['requestId']=True
        message=dict(method='serverRequest/resolved',params=resolved)
    elif progress_kind in {'assistant_completed','compaction'}:
        message=dict(method='item/completed',params=dict(params,item=dict(id='public-one',
            type='agentMessage' if progress_kind=='assistant_completed' else 'contextCompaction',
            text='Continuing.',phase='commentary')))
    elif progress_kind=='delta':
        message=dict(method='item/reasoning/textDelta',params=dict(params,itemId=item['id']))
    else:
        method='item/started' if progress_kind.endswith('_started') else 'item/completed'
        message=dict(method=method,params=dict(params,item=item))
    transport.receive(message,'Private prompt')
    assert transport.waiting_for_approval
    assert transport.pending_approvals=={('str','approval-1')}
    if progress_kind=='other_started':
        transport.receive(dict(method='item/completed',params=dict(params,item=item)),'Private prompt')
    assert not transport.has_open_tool()
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert not any(request['method']=='turn/interrupt' for request in sent)
    transport.close()


@pytest.mark.parametrize('first_id',['approval-1','2'])
def test_concurrent_approvals_wait_for_each_matching_resolution(tmp_path,monkeypatch,first_id):
    transport,_,_,sent=ready(tmp_path)
    before=transport.last_progress_at
    for request_id in (first_id,2):
        row=dict(id=request_id,method='item/fileChange/requestApproval',params=dict(body='PRIVATE_APPROVAL_BODY'))
        for selected in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
            transport.receive(selected,'Private prompt')
    assert transport.pending_approvals=={('str',first_id),('int',2)}
    now=before+100
    monkeypatch.setattr(rpc.time,'monotonic',lambda:now)
    def resolve(request_id):
        row=dict(method='serverRequest/resolved',params=dict(requestId=request_id))
        for selected in rpc.native_lines(io.BytesIO((json.dumps(row)+'\n').encode())):
            transport.receive(selected,'Private prompt')
    resolve(first_id)
    assert transport.waiting_for_approval and transport.pending_approvals=={('int',2)}
    assert transport.last_progress_at==now
    assert transport.check_stall(now+100,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert not any(request['method']=='turn/interrupt' for request in sent)
    now+=101
    resolve(2)
    assert not transport.waiting_for_approval and transport.pending_approvals==set()
    assert transport.last_progress_at==now
    assert transport.check_stall(now+.14,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert transport.check_stall(now+.16,stall_seconds=.15,grace_seconds=.15)=='interrupt_sent'
    assert sent[-1]['method']=='turn/interrupt'


@pytest.mark.parametrize('value',['-1','nan','inf'])
def test_stall_configuration_rejects_unbounded_intervals(monkeypatch,value):
    monkeypatch.setenv('SCID_NATIVE_STALL_SECONDS',value)
    with pytest.raises(ValueError,match='finite and nonnegative'):
        rpc._stall_setting(None,'SCID_NATIVE_STALL_SECONDS',rpc.DEFAULT_STALL_SECONDS)


@pytest.mark.parametrize('late_event',['tool','approval'])
def test_stall_interrupt_grace_deadline_survives_late_events(tmp_path,late_event):
    transport,_,_,sent=ready(tmp_path)
    now=transport.last_progress_at+.16
    assert transport.check_stall(now,stall_seconds=.15,grace_seconds=.15)=='interrupt_sent'
    if late_event=='tool':
        transport.receive(dict(method='item/started',params=dict(threadId=transport.thread,
            turnId=transport.turn,item=dict(id='late-tool',type='mcpToolCall',status='inProgress'))),
            'Private prompt')
        assert transport.has_open_tool()
    elif late_event=='approval':
        transport.receive(dict(method='scidiscovery/approvalRequest',params={}), 'Private prompt')
        assert transport.waiting_for_approval
    elif late_event=='progress_dropped':
        transport.receive(dict(method='scidiscovery/progressDropped',params={}), 'Private prompt')
        assert transport.progress_limited
    else:
        transport.multi_agent=True
    assert transport.check_stall(now+.14,stall_seconds=.15,grace_seconds=.15)=='continue'
    assert transport.check_stall(now+.16,stall_seconds=.15,grace_seconds=.15)=='abort'
    assert [request['method'] for request in sent].count('turn/interrupt')==1
    transport.finished=True
    assert transport.check_stall(now+.17,stall_seconds=.15,grace_seconds=.15)=='continue'


def test_multi_agent_turn_is_exempt_from_stall_interrupt(tmp_path):
    transport,_,_,sent=ready(tmp_path,multi_agent=True)
    for elapsed in (.16,100,1000):
        assert transport.check_stall(transport.last_progress_at+elapsed,
            stall_seconds=.15,grace_seconds=.15)=='continue'
    assert transport.stall_requested_at is None and not transport.stalled
    assert not any(request['method']=='turn/interrupt' for request in sent)


@pytest.mark.parametrize('request_id',[None,True,'x'*257])
def test_unidentified_approval_resolution_keeps_id_tracked_requests(tmp_path,request_id):
    transport,_,_,_=ready(tmp_path)
    transport.receive(dict(id=request_id,method='item/fileChange/requestApproval',params={}), 'Private prompt')
    transport.receive(dict(method='scidiscovery/approvalRequest',params=dict(requestId='approval-1')), 'Private prompt')
    assert transport.pending_approvals=={('unidentified',None),('str','approval-1')}
    # Invalid resolution IDs cannot stand in for missing IDs or tracked IDs.
    if request_id is not None:
        transport.receive(dict(method='serverRequest/resolved',params=dict(requestId=request_id)), 'Private prompt')
        assert transport.pending_approvals=={('unidentified',None),('str','approval-1')}
    transport.receive(dict(method='serverRequest/resolved',params={}), 'Private prompt')
    assert transport.waiting_for_approval and transport.pending_approvals=={('str','approval-1')}


def test_pending_approvals_are_bounded_and_duplicate_ids_do_not_overflow(tmp_path):
    transport,_,events,_=ready(tmp_path)
    def approval(request_id):
        transport.receive(dict(id=request_id,method='item/fileChange/requestApproval',params={}), 'Private prompt')
    for request_id in range(256):approval(request_id)
    assert len(transport.pending_approvals)==256 and not transport.progress_limited
    approval(0)
    assert len(transport.pending_approvals)==256 and not transport.progress_limited
    approval('overflow')
    assert len(transport.pending_approvals)==256 and ('str','overflow') not in transport.pending_approvals
    assert transport.progress_limited and events[-1]==dict(type='native.progress_limited')
    for request_id in range(256):
        transport.receive(dict(method='serverRequest/resolved',params=dict(requestId=request_id)), 'Private prompt')
    assert not transport.waiting_for_approval
    # Lost approval coverage remains conservative after all retained IDs resolve.
    assert transport.check_stall(transport.last_progress_at+100,stall_seconds=.15,grace_seconds=.15)=='continue'


@pytest.mark.parametrize('status',['completed','failed','interrupted','inProgress'])
def test_only_valid_terminal_completion_clears_pending_approvals(tmp_path,status):
    transport,_,_,_=ready(tmp_path)
    transport.receive(dict(id='approval-1',method='item/fileChange/requestApproval',params={}), 'Private prompt')
    transport.receive(dict(method='scidiscovery/approvalRequest',params={}), 'Private prompt')
    params=dict(threadId=transport.thread,turnId=transport.turn)
    if status=='completed':
        transport.receive(dict(method='item/completed',params=dict(params,
            item=dict(type='agentMessage',phase='final_answer',text='{}'))), 'Private prompt')
        assert transport.waiting_for_approval
    message=dict(method='turn/completed',params=dict(threadId=transport.thread,
        turn=dict(id=transport.turn,status=status)))
    if status=='inProgress':
        with pytest.raises(ValueError,match='Native terminal status unavailable'):
            transport.receive(message,'Private prompt')
        assert not transport.finished and transport.waiting_for_approval
        assert transport.pending_approvals=={('str','approval-1'),('unidentified',None)}
    else:
        transport.receive(message,'Private prompt')
        assert transport.finished and not transport.waiting_for_approval
        assert transport.pending_approvals==set()


def test_server_request_resolved_rejects_foreign_thread(tmp_path):
    transport,_,_,_=ready(tmp_path)
    transport.receive(dict(method='scidiscovery/approvalRequest',params={}), 'Private prompt')
    before=transport.last_progress_at
    with pytest.raises(ValueError,match='Native notification thread changed'):
        transport.receive(dict(method='serverRequest/resolved',params=dict(threadId='foreign-thread')),
            'Private prompt')
    assert transport.waiting_for_approval and transport.last_progress_at==before


def test_stall_disabled_and_progress_refresh(tmp_path):
    transport,_,_,sent=ready(tmp_path)
    before=transport.last_progress_at
    assert transport.check_stall(before+1000,stall_seconds=0,grace_seconds=.15)=='continue'
    transport.receive(dict(method='item/started',params=dict(threadId=transport.thread,turnId=transport.turn,
        item=dict(id='reason-one',type='reasoning'))),'Private prompt')
    assert transport.last_progress_at>=before
    now=transport.last_progress_at+.16
    assert transport.check_stall(now,stall_seconds=.15,grace_seconds=.15)=='interrupt_sent'
    assert sent[-1]['method']=='turn/interrupt'
    assert transport.check_stall(now+.16,stall_seconds=.15,grace_seconds=.15)=='abort'


@pytest.mark.parametrize('message',[
    'Private ordinary provider prose', '{invalid JSON',
    json.dumps(dict(status=400,error=dict(type='invalid_request_error',message='Other invalid input'))),
    json.dumps(dict(status=400,error=dict(type='invalid_request_error',
        message="Invalid 'input[104].arguments': string too long")))+' '*16384,
])
def test_other_or_unbounded_provider_messages_do_not_project_poison_code(message):
    assert rpc._provider_error_code(dict(message=message)) is None


def test_stall_settings_allow_env_overrides_and_explicit_disable(monkeypatch):
    monkeypatch.setenv('SCID_NATIVE_STALL_SECONDS','1.5')
    monkeypatch.setenv('SCID_NATIVE_STALL_GRACE_SECONDS','2.5')
    assert rpc._stall_setting(None,'SCID_NATIVE_STALL_SECONDS',rpc.DEFAULT_STALL_SECONDS)==1.5
    assert rpc._stall_setting(None,'SCID_NATIVE_STALL_GRACE_SECONDS',rpc.DEFAULT_STALL_GRACE_SECONDS)==2.5
    assert rpc._stall_setting(0,'SCID_NATIVE_STALL_SECONDS',rpc.DEFAULT_STALL_SECONDS)==0


def test_resumed_unacknowledged_turn_cannot_bind_delayed_poisoned_completion(tmp_path):
    events=[]
    d=declaration(tmp_path,resumed='thread-one')
    transport=rpc.Transport(d,emit=events.append,send=lambda _:None)
    transport.initialize()
    transport.receive(dict(id=1,result={}), 'Private prompt')
    transport.receive(started(d), 'Private prompt')
    assert transport.stage==3 and transport.turn is None
    payload=dict(message=json.dumps(dict(status=400,error=dict(type='invalid_request_error',
        message="Invalid 'input[104].arguments': string too long. PRIVATE_PAYLOAD"))))
    with pytest.raises(ValueError,match='^Native turn metadata unavailable$') as caught:
        transport.receive(dict(method='turn/completed',params=dict(threadId='thread-one',
            turn=dict(id='previous-turn',status='failed',error=payload))), 'Private prompt')
    assert transport.turn is None and transport.finished is False
    transport.diagnostic('turn_completion',rpc.diagnostic_code(caught.value),error=caught.value)
    assert events[-1]['diagnostic']['original_call_state']=='unknown'
    assert not any(event['type'] in {'turn.started','turn.failed'} for event in events)
    assert 'PRIVATE_PAYLOAD' not in json.dumps(events)


@pytest.mark.parametrize('status,target,length_code,expected',[
    (None,'detail',False,None),
    (500,'param',True,None),
    (400,'detail',False,'native_session_payload_invalid'),
    (400,'detail',True,'native_session_payload_invalid'),
    (400,'param',False,'native_session_payload_invalid'),
    (400,'param',True,'native_session_payload_invalid'),
    (400,'unrelated',False,None),
    (400,'unrelated',True,None),
])
def test_payload_invalid_requires_http_400_and_oversized_input(status,target,length_code,expected):
    inner=dict(type='invalid_request_error',message=(
        "Invalid 'input[2].arguments': " if target=='detail' else 'Invalid field: ')+
        ('length exceeded' if length_code else 'string too long'))
    if target=='param':inner['param']='input[2].arguments'
    elif target=='unrelated':inner['param']='metadata.description'
    if length_code:inner['code']='string_above_max_length'
    envelope=dict(error=inner)
    if status is not None:envelope['status']=status
    assert rpc._provider_error_code(dict(message=json.dumps(envelope)))==expected


@pytest.mark.parametrize('request_id,layout',[('approval:7','jsonrpc_first'),(-5,'params_between'),(2,'method_last')])
def test_approval_controls_scan_top_level_keys_without_decoding_body(monkeypatch,request_id,layout):
    method='item/commandExecution/requestApproval'
    if layout=='jsonrpc_first':
        message=dict(jsonrpc='2.0',id=request_id,method=method,params=dict(body='PRIVATE_BODY'))
    elif layout=='params_between':
        message=dict(id=request_id,params={},method=method)
    else:
        message=dict(id=request_id,params=dict(method='nested/decoy',body='PRIVATE_BODY'),method=method)
    wire=(json.dumps(message)+'\n').encode()
    assert rpc.selected_line(wire)
    def forbidden(*args,**kwargs):pytest.fail('Approval body was decoded')
    monkeypatch.setattr(rpc.json,'loads',forbidden)
    monkeypatch.setattr(rpc,'metadata_json',forbidden)
    assert list(rpc.native_lines(io.BytesIO(wire)))==[
        dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id))]


def test_nested_method_is_never_an_approval_or_top_level_response_method():
    nested=b'{"id":2,"params":{"method":"item/commandExecution/requestApproval"}}\n'
    assert rpc._server_request_id(nested)==(False,None)
    assert rpc.selected_line(nested)
    request=b'{"id":2,"params":{},"method":"unknown/request"}\n'
    assert not rpc.selected_line(request)


def test_run_rechecks_stall_deadline_before_accepting_queued_terminal(tmp_path,monkeypatch):
    d=declaration(tmp_path)
    now=[100.0]
    waits=[]
    responses=[dict(id=1,result={}),started(d),dict(id=3,result=dict(turn=dict(id='turn-one')))]
    class Messages:
        def get(self,*,timeout):
            waits.append(timeout)
            if responses:return responses.pop(0),None
            if len(waits)==4:
                now[0]=100.2
                raise rpc.queue.Empty
            if len(waits)==5:
                now[0]=100.3
                raise rpc.queue.Empty
            # This terminal arrives while the final bounded wait crosses grace.
            assert timeout==pytest.approx(.05)
            now[0]=100.351
            return dict(method='turn/completed',params=dict(threadId='thread-one',
                turn=dict(id='turn-one',status='interrupted'))),None
    class Reader:
        def __init__(self,**kwargs):pass
        def start(self):pass
    class Process:
        stdin=io.BytesIO()
        stdout=io.BytesIO()
        def poll(self):return 0
        def wait(self,**kwargs):return 0
    monkeypatch.setattr(rpc,'invocation',lambda _:d)
    monkeypatch.setattr(rpc.subprocess,'Popen',lambda *args,**kwargs:Process())
    monkeypatch.setattr(rpc.threading,'Thread',Reader)
    monkeypatch.setattr(rpc.queue,'Queue',Messages)
    monkeypatch.setattr(rpc.time,'monotonic',lambda:now[0])
    output=io.StringIO()
    assert rpc.run([], 'Private prompt',output=output,stall_seconds=.15,stall_grace_seconds=.15)==1
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    assert len(waits)==6 and all(0<=wait<=.1 for wait in waits)
    assert events[-2]['diagnostic']['code']=='native_turn_stalled'
    assert events[-2]['diagnostic']['original_call_state']=='unknown'
    assert not any(event['type'] in {'turn.interrupted','turn.completed','turn.failed'} for event in events)
    assert not d['pending'].exists()


@pytest.mark.parametrize('status,code',[('failed','usageLimitExceeded'),('interrupted',None),('failed','payload')])
def test_stalled_terminal_retains_provider_code_and_quota_stop(tmp_path,status,code):
    transport,_,events,_=ready(tmp_path)
    transport.stalled=True
    error=(dict(codexErrorInfo=code) if code!='payload' else dict(message=json.dumps(dict(
        status=400,error=dict(type='invalid_request_error',
            message="Invalid 'input[0]': string too long")))))
    transport.receive(dict(method='turn/completed',params=dict(threadId=transport.thread,
        turn=dict(id=transport.turn,status=status,error=error))),'Private prompt')
    expected={'usageLimitExceeded':'usage_limit_exceeded','payload':'native_session_payload_invalid'}.get(
        code,'native_turn_stalled')
    assert events[-1]['error']['code']==expected
    assert events[-2]['diagnostic']['code']==(
        'native_execution_stopped' if code=='usageLimitExceeded' else 'native_turn_stalled')
    assert transport.finished and transport.stall_emitted
    if code=='usageLimitExceeded':
        failure=backends.Codex.event(None,events[-1])['failure']
        assert native_recovery.provider_quota_exhausted(failure)
        decision=native_recovery.decision(dict(native_failure=failure,terminal_observed=False),
            native_recovery.policy({}),native_recovery.counters([]),session_available=True)
        assert decision['reason']=='provider_quota_exhausted' and decision['action']=='stop'


@pytest.mark.parametrize('matched',[True,False])
@pytest.mark.parametrize('quota',[True,False])
def test_stalled_error_notification_emits_only_matching_quota(tmp_path,matched,quota):
    transport,_,events,_=ready(tmp_path)
    transport.stalled=True
    before=len(events)
    transport.receive(dict(method='error',params=dict(threadId=transport.thread,
        turnId=transport.turn if matched else 'foreign-turn',
        error=dict(codexErrorInfo='usageLimitExceeded' if quota else 'other'))),'Private prompt')
    assert len(events)==before+int(matched and quota)
    if matched and quota:assert events[-1]['error']['code']=='usage_limit_exceeded'


@pytest.mark.parametrize('request_id,layout',[
    (41,'method_params_id'),('job"key','id_params_method'),
    ('job\\key','method_params_id'),('α🙂','id_params_method'),
])
def test_approval_controls_after_long_params_never_decode_opaque_body(monkeypatch,request_id,layout):
    method='item/tool/requestUserInput'
    body=dict(body='PRIVATE_APPROVAL_BODY'*200)
    message=(dict(method=method,params=body,id=request_id) if layout=='method_params_id'
        else dict(id=request_id,params=body,method=method))
    wire=(json.dumps(message)+'\n').encode()
    assert rpc.MAX_HEADER<len(wire)<rpc.MAX_EVENT and rpc.selected_line(wire)
    def forbidden(*args,**kwargs):pytest.fail('Opaque approval was decoded')
    monkeypatch.setattr(rpc.json,'loads',forbidden)
    monkeypatch.setattr(rpc,'metadata_json',forbidden)
    assert list(rpc.native_lines(io.BytesIO(wire)))==[
        dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id))]


@pytest.mark.parametrize('name',['turn/completed','error'])
def test_jsonrpc_first_control_routing_and_event_bounds(name):
    message=dict(jsonrpc='2.0',method=name,params=dict(threadId='thread-one',
        turn=dict(id='turn-one',status='interrupted'),requestId=2))
    wire=(json.dumps(message)+'\n').encode()
    assert rpc.selected_line(wire)
    assert list(rpc.native_lines(io.BytesIO(wire)))[0]['method']==name
    large=(json.dumps(dict(message,params=dict(opaque='X'*rpc.MAX_EVENT)))+'\n').encode()
    assert rpc.selected_line(large)==(name in {'turn/started','turn/completed'})


def test_unknown_method_after_long_params_cannot_borrow_rpc_id(monkeypatch):
    wire=(json.dumps(dict(id=2,params=dict(body='PRIVATE_BODY'*300),method='unknown/request'))+'\n').encode()
    assert not rpc.selected_line(wire)
    monkeypatch.setattr(rpc,'metadata_json',lambda *args,**kwargs:pytest.fail('Unknown method decoded'))
    assert list(rpc.native_lines(io.BytesIO(wire)))==[]


def test_stream_metadata_scalars_do_not_use_json_decoder(monkeypatch):
    monkeypatch.setattr(rpc.json,'loads',lambda *args,**kwargs:pytest.fail('Stream scalar decoded by json'))
    raw=b'{"id":41,"method":"job\\\"key","params":{"opaque":"PRIVATE_BODY"}}\n'
    assert rpc._stream_message(io.BytesIO(raw),b'',dict(id=True,method=True))==dict(id=41,method='job"key')
    assert rpc._control_string(b'"\\ud83d\\ude42"')=='🙂'
    assert rpc._control_string(b'"'+b'\\u0078'*257+b'"') is None


@pytest.mark.parametrize('raw,expected',[
    (b'"quote\\\"slash\\\\solidus\\/"','quote"slash\\solidus/'),
    (b'"\\b\\f\\n\\r\\t"','\b\f\n\r\t'),
    (b'"\\q"',None),(b'"bad\x01"',None),(b'"\\u12zz"',None),
    (b'"\\udc00"',None),(b'"\\ud800"',None),(b'"\\ud800\\u0041"',None),
    (b'"\xff"',None),
])
def test_control_string_escape_decoder_is_bounded_and_strict(raw,expected):
    assert rpc._control_string(raw)==expected


def test_jsonrpc_first_resolution_matches_escaped_approval_id(tmp_path):
    transport,_,_,_=ready(tmp_path)
    request_id='job"key'
    transport.receive(dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id)),'Private prompt')
    wire=(json.dumps(dict(jsonrpc='2.0',method='serverRequest/resolved',
        params=dict(threadId=transport.thread,requestId=request_id)))+'\n').encode()
    for selected in rpc.native_lines(io.BytesIO(wire)):transport.receive(selected,'Private prompt')
    assert not transport.waiting_for_approval


def test_compaction_completion_without_id_releases_only_compaction_intervals(tmp_path):
    transport,_,events,_=ready(tmp_path)
    params=dict(threadId=transport.thread,turnId=transport.turn)
    for kind,item_id in [('contextCompaction','compact-one'),('contextCompaction','compact-two'),
            ('fileChange','file-one')]:
        transport.receive(dict(method='item/started',params=dict(params,item=dict(type=kind,id=item_id))), 'Private prompt')
    assert transport.active_compactions=={'compact-one','compact-two'}
    transport.receive(dict(method='item/completed',params=dict(params,item=dict(type='contextCompaction'))),'Private prompt')
    assert not transport.active_compactions and transport.active_other_items=={'file-one'}
    assert transport.has_open_tool() and events[-1]==dict(type='context.compacted')
    transport.receive(dict(method='item/completed',params=dict(params,item=dict(type='fileChange',id='file-one'))),'Private prompt')
    assert not transport.has_open_tool()
    assert transport.check_stall(transport.last_progress_at+.16,stall_seconds=.15,grace_seconds=.15)=='interrupt_sent'


@pytest.mark.parametrize('overflow',['compaction','other','progress','approval','dropped'])
def test_tracking_loss_clears_all_active_sets(tmp_path,overflow):
    transport,_,events,_=ready(tmp_path)
    transport.active_compactions.add('compact-one')
    transport.active_other_items.add('other-one')
    transport.progress_items['reason-one']='reasoning'
    params=dict(threadId=transport.thread,turnId=transport.turn)
    if overflow in ('compaction','other','progress'):
        target=(transport.active_compactions if overflow=='compaction' else transport.active_other_items
            if overflow=='other' else transport.progress_items)
        for index in range(256):
            if isinstance(target,dict):target[str(index)]='reasoning'
            else:target.add(str(index))
        kind={'compaction':'contextCompaction','other':'fileChange','progress':'reasoning'}[overflow]
        message=dict(method='item/started',params=dict(params,item=dict(id='overflow',type=kind)))
    elif overflow=='approval':
        transport.pending_approvals={('int',index) for index in range(256)}
        message=dict(method='scidiscovery/approvalRequest',params=dict(requestId='overflow'))
    else:message=dict(method='scidiscovery/progressDropped',params=params)
    transport.receive(message,'Private prompt')
    assert transport.progress_limited
    assert not transport.active_compactions and not transport.active_other_items and not transport.progress_items
    assert events[-1]==dict(type='native.progress_limited')


@pytest.mark.parametrize('multi_agent',[False,True])
@pytest.mark.parametrize('item_id',['tool:1','invalid/id'])
def test_invalid_wire_item_identity_marks_loss_and_foreign_agent_is_ignored(tmp_path,multi_agent,item_id):
    transport,_,events,_=ready(tmp_path,multi_agent=multi_agent)
    transport.active_compactions.add('compact-one')
    wire=(json.dumps(dict(method='item/started',params=dict(threadId='child-thread',
        turnId='child-turn',item=dict(id=item_id,type='fileChange'))))+'\n').encode()
    selected=list(rpc.native_lines(io.BytesIO(wire)))
    assert selected==[dict(method='scidiscovery/progressDropped',params=dict(threadId='child-thread'))]
    transport.receive(selected[0],'Private prompt')
    assert transport.progress_limited is (not multi_agent)
    assert transport.active_compactions==({'compact-one'} if multi_agent else set())
    assert (events[-1]['type']=='native.progress_limited') is (not multi_agent)


@pytest.mark.parametrize('param',[False,'metadata.description','input'])
def test_payload_invalid_param_when_present_must_identify_input(param):
    error=dict(status=400,error=dict(type='invalid_request_error',param=param,
        message="Invalid 'input[0]': string too long",code='string_above_max_length'))
    assert rpc._provider_error_code(dict(message=json.dumps(error))) is None


@pytest.mark.parametrize('detail',["Prefix Invalid 'input[0]': string too long",None])
def test_payload_invalid_without_param_requires_message_prefix(detail):
    error=dict(status=400,error=dict(type='invalid_request_error',message=detail,
        code='string_above_max_length'))
    assert rpc._provider_error_code(dict(message=json.dumps(error))) is None


@pytest.mark.parametrize('activity',['tool','approval'])
def test_queued_activity_crossing_stall_interval_is_processed_before_new_interrupt(tmp_path,monkeypatch,activity):
    d=declaration(tmp_path);now=[100.0];sent=[]
    responses=[dict(id=1,result={}),started(d),dict(id=3,result=dict(turn=dict(id='turn-one')))]
    params=dict(threadId='thread-one',turnId='turn-one')
    active=(dict(method='item/started',params=dict(params,item=dict(id='tool-one',type='mcpToolCall',status='inProgress')))
        if activity=='tool' else dict(method='scidiscovery/approvalRequest',params=dict(requestId=41)))
    responses.extend([active,dict(method='item/completed',params=dict(params,
        item=dict(type='agentMessage',text='{}',phase='final_answer'))),
        dict(method='turn/completed',params=dict(threadId='thread-one',turn=dict(id='turn-one',status='completed')))])
    class Messages:
        def get(self,*,timeout):
            if len(responses)==3:now[0]=100.2
            return responses.pop(0),None
    class Reader:
        def __init__(self,**kwargs):pass
        def start(self):pass
    class Input(io.BytesIO):
        def write(self,data):sent.append(json.loads(data));return super().write(data)
    class Process:
        stdin=Input();stdout=io.BytesIO()
        def poll(self):return 0
        def wait(self,**kwargs):return 0
    monkeypatch.setattr(rpc,'invocation',lambda _:d)
    monkeypatch.setattr(rpc.subprocess,'Popen',lambda *args,**kwargs:Process())
    monkeypatch.setattr(rpc.threading,'Thread',Reader)
    monkeypatch.setattr(rpc.queue,'Queue',Messages)
    monkeypatch.setattr(rpc.time,'monotonic',lambda:now[0])
    assert rpc.run([],'Private prompt',output=io.StringIO(),stall_seconds=.15,stall_grace_seconds=.15)==0
    assert not any(message.get('method')=='turn/interrupt' for message in sent)
    assert d['pending'].read_text()=='{}'


@pytest.mark.parametrize('legacy', [False, True])
def test_mac_codex_symlink_keeps_launcher_and_grants_resolved_target(tmp_path, monkeypatch, legacy):
    from contextlib import nullcontext
    from scidiscovery.research_loop import access_plan, budget_notice, mac_codex, mac_input_view
    from scidiscovery.research_loop.storage_policy import Deadline

    root = tmp_path.resolve()
    home, work = root / 'home', root / 'task'
    home.mkdir()
    (work / 'work').mkdir(parents=True)
    target = root / 'codex.js'
    target.touch(mode=0o700)
    launcher = root / 'bin' / 'codex'
    launcher.parent.mkdir()
    launcher.symlink_to('../codex.js')
    monkeypatch.setenv('PATH', str(launcher.parent))
    options = None if legacy else backends._native_options({})
    backend = backends.Codex(dict(native_launcher_argv=['codex'], native_options=options),
                             schema_transport='prompt')
    args = backend.launch(dict(model='fixture'), work, root / 'pending', None, 'test')
    plan = access_plan.AccessPlan((), None, (work / 'work',), (), ())
    monkeypatch.setattr(mac_input_view, 'task_view', lambda *a, **kw: nullcontext((plan, ())))
    context = Deadline(10)
    probes = []

    def inventory(argv, directory, env, *, method, **kwargs):
        assert env['CODEX_HOME'] == str(home) and directory == work
        probes.append((argv[0], method))
        if method == 'skills/list':
            return dict(data=[dict(cwd=str(work), errors=[], skills=[])])
        if method == 'hooks/list':
            from test_budget_notice import hook_metadata
            return hook_metadata(work, declared=budget_notice.definition(work, 0))
        return dict(config=dict(mcp_servers={}))

    monkeypatch.setattr(budget_notice, '_metadata_request', inventory)
    facts = mac_codex.launch_facts(backend, dict(root=root, work=work, job={}, native={}),
                                   home=home, args=args, code_mounts=[], context=context)
    if legacy:
        command = backend.wrap_launch(args, facts)
        assert probes == [(str(launcher), method) for method in ('config/read', 'skills/list')]
    else:
        backend.stage_notice(work)
        command, _ = backend.prepare_launch(args, work, 0, {}, facts, context)
        assert probes == [(str(launcher), method) for method in ('config/read', 'skills/list', 'hooks/list')]
        command = command[command.index('--')+1:]
    declaration = rpc.invocation(command)
    assert declaration['command'][0] == str(launcher)
    rules = declaration['config']['permissions'][rpc.NATIVE_PROFILE]['filesystem']
    assert rules[str(target)] == 'read'
    assert str(launcher) not in rules
    with pytest.raises(ValueError, match='standard Codex launcher'):
        rpc.invocation([str(target), *command[1:]])


def test_npm_codex_limits_runtime_to_exact_packages_and_node(tmp_path, monkeypatch):
    import os
    from scidiscovery.research_loop import mac_codex
    root = tmp_path.resolve()
    package = root / 'node_modules/@openai/codex'
    executable = package / 'bin/codex.js'
    executable.parent.mkdir(parents=True)
    executable.touch()
    node = root / 'node'
    monkeypatch.setenv('PATH', str(root))
    with pytest.raises(mac_codex.UnsupportedExecution, match='Node.js'):
        mac_codex._npm_runtime(executable, str(root))
    node.touch(mode=0o700)
    preferred = root / 'bin/node'
    preferred.parent.mkdir()
    preferred.touch(mode=0o700)
    assert mac_codex._npm_runtime(executable, str(preferred.parent)+os.pathsep+str(root))[0] == preferred
    monkeypatch.setattr(mac_codex.os, 'uname', lambda: type('Host', (), {'machine': 'arm64'})())
    native = package.parent / 'codex-darwin-arm64'
    native.mkdir()
    assert set(mac_codex._npm_runtime(executable, str(root))) == {node, package, native}
    native.rmdir()
    native.symlink_to(root)
    assert set(mac_codex._npm_runtime(executable, str(root))) == {node, package}
    assert not mac_codex._npm_runtime(root / 'codex.js', str(root))


def profile_argv(work, *, writable=True):
    mode = 'write' if writable else 'read'
    return ['codex', 'exec', '-C', str(work), '--output-last-message', str(work/'pending'),
            '--model', 'fixture', '-c', 'default_permissions="scid-native"',
            '-c', 'permissions.scid-native.filesystem={":minimal"="read","/sample"="'+mode+'"}',
            '-c', 'permissions.scid-native.network.enabled=false']


def worker_config(d):
    return dict(d['config'], approval_policy='never', web_search='disabled', notify=[],
                features=dict(apps=False, plugins=False, multi_agent=False),
                mcp_servers=dict(audit=dict(enabled=False, env=dict(KEY='SECRET'))))


@pytest.mark.parametrize('resumed', [False, True])
def test_named_profile_wire_requires_config_and_thread_agreement(tmp_path, resumed):
    args = profile_argv(tmp_path)
    if resumed:
        args.extend(['resume', 'thread-one'])
    d = rpc.invocation(args)
    assert not any('sandbox_mode' in arg for arg in d['command'])
    sent = []
    transport = rpc.Transport(d, emit=lambda _: None, send=sent.append)
    transport.receive(dict(id=1, result={}), 'private')
    assert sent[-1]['method'] == 'config/read'
    config = dict(worker_config(d), developer_instructions='SECRET')
    line = json.dumps(dict(result=dict(config=config, extra='SECRET'*500), id='profile')).encode()
    message, = rpc.native_lines(io.BytesIO(line+b'\n'))
    assert 'SECRET' not in repr(message)
    transport.receive(message, 'private')
    assert sent[-1]['method'] == ('thread/resume' if resumed else 'thread/start')
    assert sent[-1]['params']['permissions'] == 'scid-native'
    assert 'sandbox' not in sent[-1]['params']
    reply = started(d)
    reply['result']['activePermissionProfile'] = dict(id='scid-native')
    reply['result']['sandbox'].update(writableRoots=['/sample'], excludeTmpdirEnvVar=True, excludeSlashTmp=True)
    transport.receive(rpc.metadata_json(json.dumps(reply).encode()), 'private')
    assert sent[-1]['method'] == 'turn/start'


@pytest.mark.parametrize('resumed', [False, True])
@pytest.mark.parametrize('policy,accepted', [
    ({}, True), (dict(networkAccess=False), True), (dict(networkAccess=True), False),
    (dict(networkAccess=None), False), (dict(networkAccess=0), False),
    (dict(writableRoots=['/sample']), False)])
def test_read_only_named_profile_network_and_roots(tmp_path, resumed, policy, accepted):
    args = profile_argv(tmp_path, writable=False)
    if resumed:
        args.extend(['resume', 'thread-one'])
    d = rpc.invocation(args)
    sent = []
    transport = rpc.Transport(d, emit=lambda _: None, send=sent.append)
    transport.receive(dict(id=1, result={}), 'private')
    transport.receive(dict(id='profile', result=dict(config=worker_config(d))), 'private')
    reply = started(d)
    reply['result'].update(activePermissionProfile=dict(id=rpc.NATIVE_PROFILE),
                           sandbox=dict(type='readOnly', **policy))
    message = rpc.metadata_json(json.dumps(reply).encode())
    if accepted:
        transport.receive(message, 'private')
        assert sent[-1]['method'] == 'turn/start'
    else:
        with pytest.raises(ValueError, match='did not match declaration'):
            transport.receive(message, 'private')
        assert all(item['method'] != 'turn/start' for item in sent)


@pytest.mark.parametrize('change', ['extra', 'network', 'default', 'thread', 'missing'])
def test_named_profile_stops_before_prompt_on_drift(tmp_path, change):
    d = rpc.invocation(profile_argv(tmp_path))
    sent = []
    transport = rpc.Transport(d, emit=lambda _: None, send=sent.append)
    transport.receive(dict(id=1, result={}), 'private')
    config = worker_config(d)
    config = json.loads(json.dumps(config))
    active = config['permissions']['scid-native']
    if change == 'extra':
        active['filesystem']['/unexpected'] = 'read'
    if change == 'network':
        active['network']['enabled'] = True
    if change == 'default':
        config['default_permissions'] = 'other'
    with pytest.raises(ValueError):
        transport.receive(dict(id='profile', result=dict(config=config)), 'private')
        assert change in ('thread', 'missing')
        reply = started(d)
        if change == 'thread':
            reply['result']['activePermissionProfile'] = dict(id='other')
        transport.receive(reply, 'private')
    assert all(item['method'] != 'turn/start' for item in sent)


def test_named_profile_rejects_legacy_override(tmp_path):
    with pytest.raises(ValueError, match='Conflicting'):
        rpc.invocation([*profile_argv(tmp_path), '--sandbox', 'workspace-write'])


@pytest.mark.parametrize('change', ['enabled', 'implicit', 'missing', 'plugin', 'notify', 'web',
                                    'mode', 'hooks', 'roots', 'network', 'missing_network'])
@pytest.mark.parametrize('resumed', [False, True])
def test_worker_denies_inherited_capabilities_before_submission(tmp_path, change, resumed):
    args = profile_argv(tmp_path)
    if resumed:
        args += ['resume', 'thread-one']
    d = rpc.invocation(args)
    config = worker_config(d)
    config['sandbox_mode'] = 'workspace-write'
    if change == 'enabled':
        config['mcp_servers']['audit']['enabled'] = True
    if change == 'implicit':
        del config['mcp_servers']['audit']['enabled']
    if change == 'missing':
        del config['mcp_servers']
    if change == 'plugin':
        config['features']['plugins'] = True
    if change == 'notify':
        config['notify'] = ['foreign']
    if change == 'web':
        config['web_search'] = 'live'
    if change == 'mode':
        config['sandbox_mode'] = 'danger-full-access'
    if change == 'hooks':
        d['trusted_hook_bypass'] = True
        d['config']['hooks'] = {}
    sent = []
    transport = rpc.Transport(d, emit=lambda _: None, send=sent.append)
    transport.receive(dict(id=1, result={}), 'private')
    with pytest.raises(ValueError):
        transport.receive(dict(id='profile', result=dict(config=config)), 'private')
        if change == 'hooks':
            assert sent[-1]['method'] == 'hooks/list'
            transport.receive(dict(id='worker-hooks', result={}), 'private')
        assert change in ('roots', 'network', 'missing_network')
        reply = started(d)
        reply['result']['activePermissionProfile'] = dict(id='scid-native')
        reply['result']['sandbox'].update(writableRoots=['/extra' if change == 'roots' else '/sample'],
            networkAccess=change == 'network', excludeTmpdirEnvVar=True, excludeSlashTmp=True)
        if change == 'missing_network':
            del reply['result']['sandbox']['networkAccess']
        transport.receive(reply, 'private')
    assert all(m['method'] != 'turn/start' for m in sent)
    if change not in ('roots', 'network', 'missing_network'):
        assert all(not m['method'].startswith('thread/') for m in sent)


@pytest.mark.parametrize('web,multi', [('disabled', True), ('cached', False), ('live', True)])
def test_profile_checks_declared_agent_tools(tmp_path, web, multi):
    d = rpc.invocation([*profile_argv(tmp_path), '-c', 'web_search="'+web+'"',
                        '-c', 'features.multi_agent='+str(multi).lower()])
    config = worker_config(d)
    config['web_search'] = web
    config['features']['multi_agent'] = multi
    rpc._verify_worker_config(d, config)
    for changed in (dict(web_search='live' if web != 'live' else 'disabled'),
                    dict(features=dict(config['features'], multi_agent=not multi))):
        with pytest.raises(ValueError):
            rpc._verify_worker_config(d, dict(config, **changed))


@pytest.mark.parametrize('request_id', ['profile', 'worker-hooks'])
@pytest.mark.parametrize('trailing_id', [True, False])
def test_inventory_uses_same_bound_before_and_during_launch(request_id, trailing_id):
    import io
    config = dict(approval_policy='never', opaque='x' * 83000)
    row = dict(id=request_id, result=dict(config=config))
    if trailing_id:
        row = dict(reversed(list(row.items())))
    wire = (json.dumps(row) + '\n').encode()
    assert rpc.MAX_EVENT < len(wire) < rpc.MAX_INVENTORY
    message, = rpc.native_lines(io.BytesIO(wire))
    actual = message['result']['config']
    assert actual['approval_policy'] == 'never'
    assert ('opaque' in actual) is (request_id == 'worker-hooks')
    ordinary = (json.dumps(dict(id=2, result=row['result'])) + '\n').encode()
    assert not rpc.selected_line(ordinary)
    assert list(rpc.native_lines(io.BytesIO(ordinary))) == []


def test_large_profile_preserves_every_grant_including_a_trailing_change():
    import io
    rules = {':minimal': 'read'}
    rules.update({f'/inputs/history/{i:05d}/' + 'x'*94: 'read' for i in range(1200)})
    profile = dict(filesystem=rules, network=dict(enabled=False))
    expected = dict(default_permissions=rpc.NATIVE_PROFILE, permissions={rpc.NATIVE_PROFILE:profile})
    wire = (json.dumps(dict(result=dict(config=expected), id='profile')) + '\n').encode()
    assert 128 * 1024 < len(wire) < rpc.MAX_INVENTORY
    reply, = rpc.native_lines(io.BytesIO(wire))
    actual = reply['result']['config']
    rpc._verify_profile(expected, actual)
    actual['permissions'][rpc.NATIVE_PROFILE]['filesystem'][next(reversed(rules))] = 'write'
    with pytest.raises(ValueError, match='differs from declaration'):
        rpc._verify_profile(expected, actual)


@pytest.mark.parametrize('request_id', rpc.INVENTORY_IDS)
@pytest.mark.parametrize('trailing_id', [False, True])
def test_oversized_inventory_reports_specific_pre_submission_failure(tmp_path, request_id, trailing_id):
    row = dict(id=request_id, result={'opaque': 'x' * (2 * rpc.MAX_INVENTORY)})
    if trailing_id:
        row = dict(reversed(list(row.items())))
        row = {'k' * 257: 0, **row}
    wire = (json.dumps(row) + '\n').encode()
    with pytest.raises(ValueError) as error:
        list(rpc.native_lines(io.BytesIO(wire)))
    events = []
    transport = rpc.Transport(declaration(tmp_path), emit=events.append, send=None)
    transport.diagnostic('event_projection', rpc.diagnostic_code(error.value), error=error.value)
    public = backends.Codex.event(None, events[-1])['transport_diagnostic']
    assert public['code'] == 'native_inventory_too_large'
    assert public['original_call_state'] == 'not_submitted'
    assert public['next_action'] == 'recheck_before_same_task_restart'


def test_oversized_ordinary_event_skips_nested_inventory_id_and_preserves_next_frame():
    row = dict(result=dict(id='profile', opaque='x' * (2 * rpc.MAX_INVENTORY)), id=2)
    wire = (json.dumps(row) + '\n').encode() + b'{"id":1,"result":{}}\n'
    assert list(rpc.native_lines(io.BytesIO(wire))) == [dict(id=1, result={})]


@pytest.mark.parametrize('reason,code', [
    ('Native permission profile unavailable', 'native_profile_unavailable'),
    ('Native permission profile differs from declaration', 'native_profile_mismatch'),
    ('Native Worker configuration differs from declaration', 'native_worker_config_mismatch'),
    ('Conflicting native permission declarations', 'native_permission_conflict'),
    ('Native permission profile response unavailable', 'native_profile_response_unavailable'),
])
def test_profile_diagnostics_preserve_unknown_call_without_replay(tmp_path, reason, code):
    transport, _, events, _ = ready(tmp_path)
    error = ValueError(reason)
    transport.diagnostic('rpc_response', rpc.diagnostic_code(error), error=error)
    public = backends.Codex.event(None, events[-1])['transport_diagnostic']
    assert public['code'] == code
    assert public['original_call_state'] == 'unknown'
    assert public['next_action'] == 'reconcile_original_without_replay'


def test_late_oversized_inventory_does_not_replay_submitted_turn(tmp_path, monkeypatch):
    row = dict(result=dict(opaque='SECRET_NATIVE_BODY' * (rpc.MAX_INVENTORY // 18 + 1)), id='profile')
    wire = (json.dumps(row) + '\n').encode()
    _run_diagnostic_fixture(tmp_path, monkeypatch, wire, 'native_inventory_too_large', 'event_projection')
