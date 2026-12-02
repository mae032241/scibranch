"""Accepted consultation plans cross real Backend/stdio boundaries using fake RPC.

The executable below is an engineering fixture: it never contacts a provider,
loads authentication, runs scientific work, or requires installed Codex/Pi.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from scidiscovery.research_loop import backends, budget_notice, continuation, contracts as c, native
from test_consultation_continuity import PROFILE, original, delta_worker, delta_guidance, render_delta
from test_native_app_server import started


FAKE_NATIVE = r'''
import json,os,pathlib,sys
fixture=json.loads(os.environ['SCID_CONSULTATION_FIXTURE'])
requests=pathlib.Path(fixture['requests'])
pathlib.Path(fixture['launch']).write_text(json.dumps(dict(
    argv=sys.argv[1:],cwd=os.getcwd(),home=os.environ.get('CODEX_HOME'))))
def receive():
    line=sys.stdin.readline()
    if not line:return None
    value=json.loads(line)
    with requests.open('a') as stream:stream.write(json.dumps(value)+'\n')
    return value
def send(value):print(json.dumps(value,separators=(',',':')),flush=True)
assert receive()['method']=='initialize'
send(dict(id=1,result={}))
assert receive()['method']=='initialized'
thread=receive()
assert thread['method'] in ('thread/start','thread/resume')
send(fixture['started'])
if fixture['reject']:
    while receive() is not None:pass
else:
    assert receive()['method']=='turn/start'
    metadata=pathlib.Path(fixture['metadata'])
    receipt=json.loads(metadata.read_text())
    receipt.update(session_id=fixture['thread'],transcript_path=fixture['transcript'],
        acknowledged=1,root_observed=True,compactions=fixture['compactions'],reported_calls=1,
        calls=dict(completed=1,failed=0,cancelled=0),tokens=fixture['tokens'])
    metadata.write_text(json.dumps(receipt))
    turn=dict(id=fixture['turn'],items=[],status='inProgress')
    send(dict(id=3,result=dict(turn=turn)))
    send(dict(method='item/completed',params=dict(threadId=fixture['thread'],turnId=fixture['turn'],
        item=dict(type='agentMessage',phase='final_answer',text='{"summary":"Synthetic consultation fixture"}'))))
    send(dict(method='turn/completed',params=dict(threadId=fixture['thread'],
        turn=dict(id=fixture['turn'],items=[],status='completed'))))
    while receive() is not None:pass
'''


def invoke(backend, profile, work, home, *, thread, turn, tokens, compactions,
           session=None, context_state=None, reported_cwd=None,
           prompt='Current task and independent advice',instruction='Current consultation role instructions'):
    """Submit once through the actual adapter, and consume its public events."""
    (work/'work').mkdir(parents=True,exist_ok=True)
    schema=work/'schema.json';schema.write_text('{}')
    pending=work/'pending.json'
    meter=backend.meter(home,work,session=session,context_state=context_state)
    backend.configure_observation(meter,work,0,thread,dict(status='available'),required=True)
    args=backend.launch(profile,work,pending,schema,instruction)
    if session is not None:
        args,_=backend.resume(args,profile,work,pending,schema,session)
    # Reuse the app-server fixture's effective launch receipt. The parent later
    # checks the real wire request independently of these supplied responses.
    response=started(dict(model=profile['model'],cwd=str(reported_cwd or work)),thread=thread)
    transcript=Path(session['path']) if session is not None else home/'sessions/advisor.jsonl'
    if session is None:transcript.write_bytes(b'opaque independent advice transcript\n')
    requests=work/'requests.jsonl';launch=work/'launch.json'
    requests.unlink(missing_ok=True)
    fixture=dict(requests=str(requests),launch=str(launch),started=response,thread=thread,turn=turn,
        metadata=str(budget_notice.metadata_path(work,0)),transcript=str(transcript),
        tokens=tokens,compactions=compactions,reject=reported_cwd is not None)
    environment=dict(PATH='/usr/bin:/bin',HOME=str(home),LANG='C.UTF-8',
        SCID_CONSULTATION_FIXTURE=json.dumps(fixture))
    backend.apply_home(environment,home,isolated=True)
    process=subprocess.Popen(backend.transport_args(args),cwd=work,env=environment,
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    try:
        output,errors=process.communicate(backend.request(prompt,
            response_schema={}),timeout=8)
    finally:
        try:os.killpg(process.pid,signal.SIGTERM)
        except ProcessLookupError:pass
        process.wait(timeout=3)
    events=[json.loads(line) for line in output.splitlines()]
    for value in events:backend.observe(meter,backend.event(value))
    backend.poll_observation(meter)
    observation=backend.finish_observation(meter,required=True)
    return dict(code=process.returncode,errors=errors,events=events,meter=meter,observation=observation,
        requests=[json.loads(line) for line in requests.read_text().splitlines()],
        launch=json.loads(launch.read_text()),pending=pending)


@pytest.mark.process_e2e
@pytest.mark.parametrize('scenario',['ordinary','reentry','not_submitted','new_context','wake','to_correction','from_correction'])
def test_same_thread_fact_deltas_and_scope_rules_cross_actual_user_and_developer_requests(tmp_path,scenario):
    root,_,settings,session,state=original(tmp_path)
    launcher=tmp_path/'codex';launcher.write_text('#!'+sys.executable+'\n'+FAKE_NATIVE);launcher.chmod(0o700)
    backend=backends.selected(dict(settings,native_launcher_argv=[str(launcher)]))
    home=Path(session['home'])
    next_advice=dict(delta_guidance('a',scope='next',text='Live next-stage direction.'),input_id='1'*32)
    research_advice=dict(delta_guidance('b',text='Live research advice retained.'),input_id='2'*32)
    first=delta_worker(3 if scenario=='from_correction' else 1,options=['I-first'],
        correction=scenario=='from_correction')
    third=delta_worker(5 if scenario=='from_correction' else 3,statements=[research_advice],
        options=['I-third'],correction=scenario=='to_correction')
    current=third;requester=first;received=[next_advice,research_advice]
    intent=dict(context_mode='same_context',worker_continuation=dict(mode='resume_requested',
        requester_step=first['step'],advice_step=third['step']-1))
    if scenario in {'reentry','wake'}:
        requester=third;received=[]
        intent=dict(context_mode='same_session',session=session)
        if scenario=='wake':intent['execution_wake']=dict(kind='retained')
    elif scenario=='not_submitted':
        intent.update(continuation_kind='reentry',explicit_recovery=True)
    elif scenario=='new_context':
        intent=dict(context_mode='new_context',worker_continuation=dict(mode='new_context',requester_step=1,advice_step=2))
    task=dict(c.response_instructions(current),**{'global':dict(objective='inputs/global/objective.md')})
    if scenario=='new_context':task.update(user_guidance=dict(statements=[dict(text=research_advice['text'])]))
    prompt,instruction,_=native.render_scientific_request(current,task,intent,
        backend_name='codex',instruction_transport='developer',requester_job=requester,
        delivered_guidance=received,execution_binding_unchanged=True,
        response_rules_delivered=scenario!='not_submitted')
    result=invoke(backend,PROFILE,c.workspace(root,3),home,thread=session['thread_id'],turn='third-turn',
        tokens=dict(input_tokens=7,cached_input_tokens=2,output_tokens=3),compactions=1,
        session=None if scenario=='new_context' else session,
        context_state=None if scenario=='new_context' else state,prompt=prompt,instruction=instruction)
    assert result['code']==0,result['errors']
    thread_request=result['requests'][2]['params']
    user_request=result['requests'][3]['params']
    sent=''.join(row['text'] for row in user_request['input'] if row['type']=='text')
    assert thread_request['developerInstructions']==instruction
    assert prompt in sent
    scoped=scenario in {'to_correction','from_correction','new_context','not_submitted'}
    assert ('"stage_response":' in sent)==scoped
    assert ('Required: ' in sent)==scoped
    assert ('"expired":[{"guidance_id":"'+('a'*32)+'"' in sent)==(scenario in {
        'ordinary','not_submitted','to_correction','from_correction'})
    if scenario=='wake':assert 'Read work/execution-results.json' in sent
    if scenario=='new_context':
        assert result['requests'][2]['method']=='thread/start' and research_advice['text'] in sent
    if scenario in {'reentry','wake'}:assert 'Task updates:' not in sent
    if scenario=='ordinary':
        fifth=delta_worker(5,statements=[research_advice],options=['I-fifth'])
        next_prompt,next_instruction,_=render_delta(fifth,third)
        next_result=invoke(backend,PROFILE,c.workspace(root,5),home,thread=session['thread_id'],turn='fifth-turn',
            tokens=dict(input_tokens=7,cached_input_tokens=2,output_tokens=3),compactions=1,
            session=session,context_state=state,prompt=next_prompt,instruction=next_instruction)
        assert next_result['code']==0,next_result['errors']
        fifth_sent=''.join(row['text'] for row in next_result['requests'][3]['params']['input'] if row['type']=='text')
        assert 'Task updates:' not in fifth_sent and '"expired":' not in fifth_sent
        assert '"stage_response":' not in fifth_sent and 'Required: ' not in fifth_sent
        assert next_instruction==instruction


@pytest.mark.process_e2e
@pytest.mark.parametrize('proof',['accepted','missing','corrupt','wrong_step','wrong_task','unknown'])
def test_native_preparation_uses_turn_input_receipt_for_live_next_guidance_missing_both_frozen_jobs(
        tmp_path,monkeypatch,proof):
    from scidiscovery.research_loop import configuration_updates,turn_input,user_guidance
    from test_native_resume_transport_process import owner_scene
    from test_native_transport_stall import _transport_guard
    root,job,record,intent,session,requests,_=owner_scene(tmp_path,monkeypatch,'delivered')
    source=c.read_job(root/'jobs/001.json')
    # Produce queue originals and its accepted receipt through their real owner.
    # This next-scope input intentionally occurs after both tasks were frozen,
    # so neither job alone can explain that the prior thread received it.
    frozen={path:path.read_bytes() for path in (root/'jobs/001.json',root/'jobs/003.json')}
    context=turn_input.begin(root,source,c.workspace(root,1),0,
        task_ref=c.record_ref(root/'jobs/001.json'),base=configuration_updates.for_job(root,source))
    turn_input.poll(context,thread=session['thread_id'],turn='requester-live-turn')
    advice=user_guidance.submit(root,'Live next-only advice must expire once.',target='W',scope='next')
    request=c.read(context['inbox']/'inbox.json')[-1]
    if proof!='unknown':
        turn_input.poll(context,event=turn_input.Inbox.receipt(request,'accepted'))
        turn_input.retire(context)
    else:turn_input.end(context)
    receipt=context['inbox']/(request['input_id']+'-accepted.json')
    if proof=='missing':receipt.unlink()
    elif proof=='corrupt':receipt.write_text('{invalid')
    elif proof in {'wrong_step','wrong_task'}:
        request['binding']['step' if proof=='wrong_step' else 'task_ref_sha256']=3 if proof=='wrong_step' else 'wrong'
        c.write(context['inbox']/(request['input_id']+'.json'),request)
    before=user_guidance.list_guidance(root)
    assert not source.get('user_guidance') and not job.get('user_guidance')
    with _transport_guard(),pytest.raises((ValueError,RuntimeError)):
        native.run_native(root,3)
    calls=[json.loads(line) for line in requests.read_text().splitlines()]
    turns=[row for row in calls if row['method']=='turn/start']
    assert len(turns)==1 and turns[0]['params']['threadId']==session['thread_id']
    text=''.join(row['text'] for row in turns[0]['params']['input'] if row['type']=='text')
    assert (advice['guidance_id'] in text)==(proof=='accepted')
    if proof=='accepted':
        assert '"expired":[{"guidance_id":"'+advice['guidance_id']+'","revision":1,"input_id":"'+request['input_id']+'"}]' in text
    assert advice['text'] not in text
    assert user_guidance.list_guidance(root)==before
    assert {path:path.read_bytes() for path in frozen}==frozen


@pytest.mark.process_e2e
@pytest.mark.parametrize('reply',['success','source-workspace'])
def test_consultation_successor_resumes_only_requester_with_current_workspace(tmp_path,reply):
    root,job,settings,session,state=original(tmp_path)
    launcher=tmp_path/'codex'
    launcher.write_text('#!'+sys.executable+'\n'+FAKE_NATIVE);launcher.chmod(0o700)
    settings=dict(settings,native_launcher_argv=[str(launcher)])
    backend=backends.selected(settings)
    source=c.workspace(root,1);work=c.workspace(root,3);home=Path(session['home'])
    originals=[Path(session['path']),root/'native-evidence/001/native-intent.json',
        root/'native-evidence/001/native-outcome.json',root/'native-evidence/001/result-identity.json',
        root/'native-evidence/002/result-identity.json']
    retained={path:path.read_bytes() for path in originals}

    # An independent A uses a new thread even though the native home is shared.
    advice_tokens=dict(input_tokens=100,cached_input_tokens=20,output_tokens=30)
    advice=invoke(backend,dict(PROFILE,model='explicit-advisor'),c.workspace(root,2),home,
        thread='independent-advisor',turn='advice-turn',tokens=advice_tokens,compactions=2)
    assert advice['code']==0,advice['errors']
    assert [row['method'] for row in advice['requests']]==[
        'initialize','initialized','thread/start','turn/start']
    assert advice['observation']['thread_id']=='independent-advisor'
    assert advice['observation']['baseline_tokens'] is None
    assert advice['observation']['tokens']==advice_tokens

    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    consumed=continuation.consultation_intent(job,plan,settings=settings,backend=backend)
    assert consumed['session']==session and consumed['worker_context_state']==state
    assert consumed['worker_continuation']['mode']=='resume_requested'
    delta=dict(input_tokens=7,cached_input_tokens=2,output_tokens=3)
    observation_text='The fitted residual grows past the second measurement.'
    task=dict(parents=[dict(role='A',relation='consultation_advice',
        conclusion='inputs/parents/002/conclusion.json',scientific_result=observation_text,
        limitations=['Only two samples.'])])
    prompt,instruction,_=native.render_scientific_request(dict(job,scientific_response_fields=[],
        handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3),task,plan,
        backend_name=backend.name,instruction_transport=backend.instruction_transport)
    result=invoke(backend,PROFILE,work,home,thread=session['thread_id'],turn='successor-turn',
        tokens=delta,compactions=1,session=consumed['session'],context_state=consumed['worker_context_state'],
        reported_cwd=source if reply=='source-workspace' else None,prompt=prompt,instruction=instruction)
    methods=[row['method'] for row in result['requests']]
    assert methods[:3]==['initialize','initialized','thread/resume']
    request=result['requests'][2]['params']
    assert request['threadId']=='original-worker' and request['excludeTurns'] is True
    assert request['cwd']==str(work) and request['model']==PROFILE['model']
    assert request['sandbox']=='workspace-write' and request['approvalPolicy']=='never'
    assert request['serviceTier']==PROFILE['service_tier']
    assert request['developerInstructions']==instruction and observation_text not in instruction
    assert result['launch']['cwd']==str(work) and result['launch']['home']==str(home)
    assert result['launch']['argv'][0:2]==['-C',str(work)]
    assert 'sandbox_workspace_write={"writable_roots"=[],"exclude_tmpdir_env_var"=false,"exclude_slash_tmp"=false,"network_access"=false}' in result['launch']['argv']
    assert 'features.multi_agent=false' in result['launch']['argv']
    assert 'web_search="disabled"' in result['launch']['argv']

    if reply=='source-workspace':
        assert result['code']==1
        assert methods==['initialize','initialized','thread/resume']
        observed=next(row for row in result['events'] if row['type']=='thread.observed')
        assert observed['thread_id']=='original-worker' and observed['mismatch_fields']==['cwd']
        diagnostic=next(backend.event(row)['transport_diagnostic'] for row in result['events']
            if row['type']=='transport.diagnostic')
        assert diagnostic['code']=='launch_binding_mismatch'
        assert diagnostic['original_call_state']=='not_submitted'
        assert not result['pending'].exists()
        assert not any(row['type']=='turn.started' for row in result['events'])
    else:
        assert result['code']==0,result['errors']
        assert methods==['initialize','initialized','thread/resume','turn/start']
        turn_request=result['requests'][3]['params']
        turn_text=''.join(item['text'] for item in turn_request['input'] if item['type']=='text')
        assert turn_text.count(observation_text)==1 and 'Only two samples.' in turn_text
        assert 'inputs/parents/002/conclusion.json' in turn_text
        assert turn_request['threadId']=='original-worker'
        assert turn_request['effort']==PROFILE['reasoning_effort']
        assert turn_request['model']==PROFILE['model'] and turn_request['serviceTier']==PROFILE['service_tier']
        thread_event=result['events'][0]
        assert thread_event['rpc_method']=='thread/resume' and thread_event['workspace']==str(work)
        assert thread_event['effective_profile']==PROFILE
        assert [row['turn_id'] for row in result['events'] if row['type']=='turn.started']==['successor-turn']
        observation=result['observation']
        assert observation['tokens']==delta and observation['baseline_tokens']==state['cursor']['terminal_tokens']
        assert observation['metadata_delivery']==dict(acknowledged=1,pending=False,fault=None)
        assert observation['context_windows']['windows_started']==4
        assert observation['context_windows']['cursor']['compactions']==1
        assert observation['session_binding']==dict(session,workspace=str(work))
        terminal=backend.event(result['events'][-1])
        assert terminal['native_terminal'] is True
        assert backend.terminal_usage(terminal,result['meter']) is None
        assert backend.terminal_usage(dict(terminal,post_exit=True),result['meter'])==delta
        # Polling the same acknowledged receipt cannot re-add historical W/A
        # costs or the already consumed context windows.
        assert backend.poll_observation(result['meter'])['tokens']==delta
        assert backend.poll_observation(result['meter'])['context_windows']['windows_started']==4
        assert json.loads(result['pending'].read_text())==dict(summary='Synthetic consultation fixture')
    assert {path:path.read_bytes() for path in originals}==retained


@pytest.mark.parametrize('thread_retained',[True,False])
def test_prelaunch_consultation_reentry_keeps_requester_scope(tmp_path,thread_retained):
    from scidiscovery.research_loop import native_recovery
    from scidiscovery.research_loop.native_usage import stream_binding
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    # The native owner merges this launch binding into an intent naming its step.
    intent=dict(step=job['step'],**continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    assert intent['context_mode']=='same_context' and intent['session']==session
    record=root/'native-evidence/003';record.mkdir()
    c.write(record/'native-intent.json',intent)
    stream=record/'native.jsonl';stream.touch()
    work=c.workspace(root,job['step'])
    meter=backend.meter(Path(session['home']),work,session=session,context_state=state)
    thread=session['thread_id'] if thread_retained else None
    identity=backend.identity(meter,thread)
    if not thread_retained:identity=dict(identity,path=None,session=None)
    reason='native_metadata_unsupported' if thread_retained else 'native_launch_failed'
    outcome=dict(native_started=False,returncode=None,stop_reason=reason,
        terminal_observed=False,native_activity_observed=False,thread_id=thread,native_identity=identity,
        native_stream=stream_binding(stream),metering=backend.snapshot_observation(meter),
        shared_inputs=dict(enforcement='not_started'),technical_diagnostic=dict(
            phase='metadata_delivery' if thread_retained else 'launch_or_declaration',
            code='native_metadata_unsupported' if thread_retained else 'native_io_error',
            original_call_state='not_submitted',thread_bound=thread_retained,turn_bound=False))
    assert native_recovery.attempt_not_submitted(outcome,intent=intent)
    # The original W session belongs to the requester workspace. This slot
    # positively never submitted, so its undelivered handoff keeps that session.
    assert continuation._pending_consultation_handoff(intent,outcome)==intent['worker_continuation']
    assert continuation._automatic_session_from_facts(root,job['step'],outcome,original=intent,policy=settings)==session
    ref=c.record_ref(record/'native-intent.json')
    stop=continuation.technical_stop_from_facts(job,outcome,intent=intent,native_intent_ref=ref,
        recovery_available=True,session_available=False)
    assert stop['expected_attempt']==0 and stop['native_intent_ref']==ref
    assert stop['after_interrupt'] is True and stop['new_context'] is True
    assert stop['supported_actions']==['worker-resume']
    with pytest.raises(continuation.ResumeUnavailable,match='^technical_restart_original_ineligible$'):
        continuation._technical_restart_gate(root,job,[record],[intent],[outcome],head=None,settings=settings)
