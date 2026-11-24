"""Actual adapter entry point and stdio RPC; no provider, auth or native home."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys

import pytest

from scidiscovery.research_loop import native_app_server as rpc
from scidiscovery.research_loop import backends, native_usage
from test_native_app_server import declaration, started


# The fixture speaks only the real app-server controls consumed by the adapter.
# It records requests once and waits at an explicit final/terminal barrier.
APP_SERVER = r'''
import json,pathlib,sys,time
requests=pathlib.Path(REQUESTS)
def send(value):
 print(json.dumps(value,separators=(',',':')),flush=True)
def receive():
 value=json.loads(sys.stdin.readline())
 with requests.open('a') as stream:
  stream.write(json.dumps(dict(id=value.get('id'),method=value['method'],params=value.get('params')))+'\n')
 return value
assert receive()['method']=='initialize'
send(dict(id=1,result={}))
assert receive()['method']=='initialized'
resume=receive()
assert resume['method']=='thread/resume'
assert resume['params']['threadId']=='thread-one'
assert resume['params']['excludeTurns'] is True
send(STARTED)
assert receive()['method']=='turn/start'
def usage(thread,turn,used):
 send(dict(method='thread/tokenUsage/updated',params=dict(threadId=thread,turnId=turn,
  tokenUsage=dict(last=dict(totalTokens=used),modelContextWindow=100))))
usage('foreign-thread' if MODE=='foreign-thread' else 'thread-one','previous-turn',90)
if MODE=='foreign-thread':
 time.sleep(.2)
 raise SystemExit(0)
usage('thread-one','turn-one',80)
response=dict(id=3,result=dict(turn=dict(id='turn-one',items=[],status='inProgress')))
notice=dict(method='turn/started',params=dict(threadId='thread-one',
 turn=dict(id='turn-one',items=[],status='inProgress')))
send(response if FIRST=='response' else notice)
usage('thread-one','foreign-turn' if MODE=='foreign-turn' else 'turn-one',42)
if MODE=='foreign-turn':
 time.sleep(.2)
 raise SystemExit(0)
send(notice if FIRST=='response' else response)
if MODE=='metadata-long':
 send(dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
  item=dict(type='agentMessage',id='x'*257,text='SECRET_NATIVE_BODY /private/binding token=private-cookie'))))
 time.sleep(.2)
 raise SystemExit(0)
send(dict(method='item/completed',params=dict(threadId='thread-one',turnId='turn-one',
 item=dict(type='agentMessage',text='{"summary":"Fixture original"}',phase='final_answer'))))
if MODE=='no-terminal':raise SystemExit(0)
until=time.monotonic()+5
while not pathlib.Path(GATE).exists():
 if time.monotonic()>until:raise SystemExit(8)
 time.sleep(.01)
send(dict(method='turn/completed',params=dict(threadId='thread-one',
 turn=dict(id='turn-one',items=[],status='completed'))))
'''


@contextmanager
def adapter(tmp_path, *, first='response', mode='complete'):
    d=declaration(tmp_path,resumed='thread-one')
    launcher=tmp_path/'codex'
    requests=tmp_path/'requests.jsonl';gate=tmp_path/'terminal-gate'
    launcher.write_text('#!'+sys.executable+'\n'+
        '\n'.join(name+'='+repr(value) for name,value in dict(
            REQUESTS=str(requests),GATE=str(gate),MODE=mode,FIRST=first,STARTED=started(d)).items())+
        '\n'+APP_SERVER)
    launcher.chmod(0o700)
    argv=[sys.executable,rpc.__file__,'--',str(launcher),'exec','--model','fixture','-C',str(tmp_path),
        '--sandbox','workspace-write','--output-last-message',str(d['pending']),
        '-c','model_reasoning_effort="high"','-c','service_tier="priority"','resume','thread-one','-']
    process=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,bufsize=0,
        start_new_session=True)
    process.stdin.write(b'Private deterministic request');process.stdin.close()
    events=[]
    def event():
        ready,_,_=select.select([process.stdout],[],[],5)
        assert ready,'Adapter did not publish its bounded transport event'
        line=process.stdout.readline()
        assert line,'Adapter closed before the expected event'
        value=json.loads(line);events.append(value);return value
    try:
        yield process,event,events,d['pending'],requests,gate
    finally:
        if process.poll() is None:
            os.killpg(process.pid,signal.SIGTERM)
        process.wait(timeout=3)
        process.stdout.close();process.stderr.close()


def request_methods(path):
    return [json.loads(line)['method'] for line in path.read_text().splitlines()]


@pytest.mark.process_e2e
@pytest.mark.parametrize('first',['response','notification'])
def test_same_thread_resume_context_before_binding_requires_original_terminal(tmp_path,first):
    with adapter(tmp_path,first=first) as (process,event,events,pending,requests,gate):
        while event()['type']!='item.completed':pass
        assert not pending.exists() and process.poll() is None
        assert [row['type'] for row in events]==[
            'thread.started','turn.started','context.reported','item.completed']
        thread=events[0]
        assert thread['thread_id']==thread['requested_thread_id']=='thread-one'
        assert thread['rpc_method']=='thread/resume'
        assert events[2]['context']['total_tokens']==42
        assert events[2]['context']['turn_id']=='turn-one'
        gate.touch()
        assert event()==dict(type='turn.completed',native_terminal=True)
        assert process.wait(timeout=3)==0
        assert json.loads(pending.read_text())==dict(summary='Fixture original')
        methods=request_methods(requests)
        assert methods==['initialize','initialized','thread/resume','turn/start']
        assert 'Private deterministic request' not in json.dumps(events)


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode,phase,code,bound',[
    ('foreign-thread','context_report','thread_identity_changed',False),
    ('foreign-turn','context_report','turn_identity_changed',True),
    ('metadata-long','event_projection','metadata_invalid',True),
    ('no-terminal','event_stream','native_terminal_unreported',True)])
def test_resume_process_rejection_or_missing_terminal_never_replays(tmp_path,mode,phase,code,bound):
    with adapter(tmp_path,mode=mode) as (process,event,events,pending,requests,gate):
        while (value:=event())['type']!='transport.diagnostic':pass
        expected=dict(phase=phase,code=code,
            original_call_state='unknown',thread_bound=True,turn_bound=bound)
        if mode!='no-terminal':
            expected['public_error']=dict(code='ValueError',
                diagnostic='ValueError: '+code.replace('_',' '))
        assert value['diagnostic']==expected
        public=backends.Codex.event(None,value)['transport_diagnostic']
        assert public==dict(expected,next_action='reconcile_original_without_replay')
        stop=native_usage.actionable_stop(dict(technical_diagnostic=public))
        assert stop==dict(public,category='technical',budgets_preserved=True,
            original_records=['native-intent.json','native-outcome.json'])
        assert process.wait(timeout=3)==1
        private_output=process.stderr.read().decode('utf-8',errors='replace')
        assert 'Private deterministic request' not in private_output+json.dumps(events)
        assert all(secret not in private_output+json.dumps(events)+json.dumps(stop) for secret in
            ('SECRET_NATIVE_BODY','/private/binding','private-cookie'))
        if mode in {'foreign-thread','foreign-turn'}:
            assert not any(row['type']=='context.reported' for row in events)
        assert not pending.exists()
        assert not any(row['type']=='turn.completed' for row in events)
        assert request_methods(requests).count('thread/resume')==1
        assert request_methods(requests).count('turn/start')==1


# Structured stage 1/2 RPC refusals, or a stage-2 thread actually reported for
# another conversation. The adapter, not this fixture, decides each fact.
REFUSING_APP_SERVER = r'''
import json,pathlib,sys
requests=pathlib.Path(REQUESTS)
def send(value):
 print(json.dumps(value,separators=(',',':')),flush=True)
def receive():
 line=sys.stdin.readline()
 if not line:return None
 value=json.loads(line)
 with requests.open('a') as stream:
  stream.write(json.dumps(dict(id=value.get('id'),method=value['method']))+'\n')
 return value
assert receive()['method']=='initialize'
if MODE=='stage-1':
 send(dict(id=1,error=dict(code=-32000,message='PRIVATE_PROVIDER_BODY')))
else:
 send(dict(id=1,result={}))
 assert receive()['method']=='initialized'
 assert receive()['method']=='thread/resume'
 send(dict(id=2,error=dict(code=-32603,message='PRIVATE_PROVIDER_BODY')) if MODE=='stage-2' else STARTED)
while receive() is not None:pass
'''


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode',['stage-1','stage-2','foreign-thread'])
def test_stage_rejection_reaches_recovery_admission_and_requester_preflight(tmp_path,mode):
    from scidiscovery.research_loop import continuation, contracts as c, native, native_recovery
    from test_consultation_continuity import (PROFILE, _advice_prompt, _automatic_successor,
        native_transport_facts, original)
    d=declaration(tmp_path,resumed='thread-one')
    launcher=tmp_path/'codex';requests=tmp_path/'requests.jsonl'
    launcher.write_text('#!'+sys.executable+'\n'+'\n'.join(name+'='+repr(value) for name,value in dict(
        REQUESTS=str(requests),MODE=mode,STARTED=started(d,thread='foreign')).items())+'\n'+REFUSING_APP_SERVER)
    launcher.chmod(0o700)
    argv=[sys.executable,rpc.__file__,'--',str(launcher),'exec','--model','fixture','-C',str(tmp_path),
        '--sandbox','workspace-write','--output-last-message',str(d['pending']),
        '-c','model_reasoning_effort="high"','-c','service_tier="priority"','resume','thread-one','-']
    process=subprocess.run(argv,input=b'Private deterministic request',capture_output=True,timeout=10)
    assert process.returncode==1
    events=[json.loads(line) for line in process.stdout.splitlines()]
    assert 'PRIVATE_PROVIDER_BODY' not in process.stdout.decode()+process.stderr.decode()
    methods=request_methods(requests)
    assert 'turn/start' not in methods and methods.count('thread/resume')==(mode!='stage-1')

    root,job,settings,session,state=original(tmp_path/'scene')
    backend=backends.selected(settings)
    facts=native_transport_facts(backend,events)
    refused=native._presubmission_rpc_rejection(process_started=True,launch_failed=False,**facts)
    assert refused is (mode!='foreign-thread')
    initial=dict(step=3,**continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    work=c.workspace(root,3)
    meter=backend.meter(Path(session['home']),work,session=session,context_state=state)
    for value in events:backend.observe(meter,backend.event(value))
    # Mirror the native owner: attempt 0 starts with no thread; only a
    # reported thread changes it, and only that can rewrite the stop reason.
    thread=next((backend.event(value)['session'] for value in events if 'session' in backend.event(value)),None)
    failure=backend.combine_failures(facts['native_failures'])
    stop='native_failure_event' if failure is not None else None
    if thread!=session['thread_id'] and not refused:stop='native_thread_changed'
    observation=backend.finish_observation(meter,required=False)
    outcome=dict(returncode=1,native_started=True,stop_reason=stop,thread_id=thread,
        cleanup='observed_group_cleaned',terminal_observed=False,native_failure=failure,
        native_activity_observed=facts['native_activity_observed'],native_thread_event=facts['native_thread_event'],
        native_identity=backend.identity(meter,thread),metering=observation,
        terminal_evidence=dict(version=1,source='native_owner_v1',
            failures=backend.terminal_failure_evidence(facts['native_failures']),completed_before=None,
            terminal=None,thread=thread,activity=facts['native_activity_observed'],final=None,ambiguous=False),
        technical_diagnostic=facts['technical_diagnostic'])
    if not refused:
        assert stop=='native_thread_changed' and facts['native_thread_event']['thread_id']=='foreign'
        assert not native_recovery.recoverable_source(outcome)
        assert continuation._pending_consultation_handoff(initial,outcome) is None
        return
    assert outcome['native_failure']['submission_stage']==int(mode[-1])
    assert native_recovery.recoverable_source(outcome)
    assert continuation._pending_consultation_handoff(initial,outcome)==initial['worker_continuation']
    retained=continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)
    assert retained==session
    intent=_automatic_successor(initial,outcome,retained)
    assert continuation._accepted_automatic_session(outcome,original=initial,backend=backend,intent=intent)==session
    source=continuation.consultation_resume_workspace(root,3,intent=intent)
    assert source==c.workspace(root,1)
    assert backend.validate_resume_session(intent['session'],source,session['home'])==session
    assert 'Retained original A advice.' in _advice_prompt(intent)
