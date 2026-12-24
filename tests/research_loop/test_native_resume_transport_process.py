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
from scidiscovery.research_loop.output_repair import OutputRepairRequired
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


OWNER_APP_SERVER = r'''
import json,os,pathlib,sys
work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE'])
fixture=json.loads(os.environ['SCID_OWNER_FIXTURE'])
requests=pathlib.Path(fixture['requests'])
def send(value):print(json.dumps(value,separators=(',',':')),flush=True)
def receive():
 line=sys.stdin.readline()
 if not line:return None
 value=json.loads(line)
 with requests.open('a') as stream:stream.write(json.dumps(value)+'\n')
 return value
mode=fixture['mode'] if not pathlib.Path(fixture['retry']).exists() else 'delivered'
assert receive()['method']=='initialize'
if mode=='stage-1':send(dict(id=1,error=dict(code=-32000,message='PRIVATE_PROVIDER_BODY')))
else:
 send(dict(id=1,result={}))
 assert receive()['method']=='initialized'
 thread=receive();assert thread['method']=='thread/resume'
 if mode=='stage-2':send(dict(id=2,error=dict(code=-32603,message='PRIVATE_PROVIDER_BODY')))
 else:
  binding=dict(fixture['started'])
  if mode=='foreign-thread':binding['result']['thread']['id']='foreign-thread'
  send(binding)
  if mode!='foreign-thread':
   turn=receive();assert turn['method']=='turn/start'
   if mode=='stage-3':send(dict(id=3,error=dict(code=-32000,message='PRIVATE_PROVIDER_BODY')))
   else:
    send(dict(id=3,result=dict(turn=dict(id='owner-turn',items=[],status='inProgress'))))
    # Delivery is positive even though this synthetic owner supplies no
    # scientific output or billing hook. Its missing usage stays unknown.
    send(dict(method='turn/completed',params=dict(threadId='original-worker',
      turn=dict(id='owner-turn',items=[],status='completed'))))
while receive() is not None:pass
'''


def owner_scene(tmp_path,monkeypatch,mode,*,correction_scope=False):
    """Real native owner and RPC; isolate host hook/namespace installation."""
    from scidiscovery.research_loop import (accepted_budget,budget,configuration_updates,
        continuation,contracts as c,controller,execution,native,profiles)
    from test_history_handoff import finish
    from test_scientific_handoff import consultation,consultation_return,parents
    from test_worker_led_strategy import publish
    public=tmp_path/'public';public.mkdir()
    goal=public/'goal';goal.write_text('Controlled native owner recovery; no scientific qualification.')
    launcher=tmp_path/'codex';launcher.write_text('#!'+sys.executable+'\n'+OWNER_APP_SERVER);launcher.chmod(0o700)
    home=tmp_path/'native-home';home.mkdir()
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,[str(launcher)],native_backend='codex',experiment_mode='external',
        max_tokens=10000,max_seconds=120,max_steps=8,model='fixture',reasoning_effort='high',service_tier='priority',
        search_policy=None,node_budget_policy={role:dict(max_observed_tokens=1000,max_seconds=20) for role in 'HWAE'},
        resume_policy=dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
            output_only=True,output_repair=True,native_home=str(home),
            automatic_recovery=dict(initial_backoff_seconds=0,max_backoff_seconds=0,max_wait_seconds=0)))
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','owner fixture')
    source_job=c.build_job(root,1,'W',[])
    source_record=execution.origin(root,1)
    source_intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        **profiles.binding(configuration_updates.for_job(root,source_job),source_job))
    c.write(source_record/'native-intent.json',source_intent)
    finish(root,1,'W',[],stage_intent='decision' if correction_scope else 'review',preserve_native_intent=True)
    from scidiscovery.research_loop import session_store
    home=session_store.prepare_codex(c.settings(root)['codex_store'])
    transcript=home/'sessions/original.jsonl';transcript.write_bytes(b'opaque requester transcript\n')
    stat=transcript.stat()
    session=dict(source='native_metadata_hooks',thread_id='original-worker',home=str(home),
        workspace=str(c.workspace(root,1)),path=str(transcript),identity=[stat.st_dev,stat.st_ino],offset=stat.st_size)
    state=dict(coverage='live',windows_started=1,reason=None,cursor=dict(thread_id='original-worker',
        compactions=0,terminal_tokens=dict(input_tokens=7,cached_input_tokens=2,output_tokens=3)))
    source_outcome=c.read(source_record/'native-outcome.json')
    source_outcome.update(terminal_observed=True,cleanup='observed_group_cleaned',thread_id='original-worker',
        native_backend='codex',native_thread_event=dict(type='thread.started',thread_id='original-worker'),
        native_identity=dict(home=str(home),session=session),metering=dict(context_windows=state))
    c.write(source_record/'native-outcome.json',source_outcome)
    advice=(c.build_job(root,2,'A',[1],evidence_return=dict(kind='delivery_review',step=1,corrections_used=0))
        if correction_scope else consultation(root,1,2))
    if correction_scope:
        publish(root,advice,science='Retained original A advice.',request=dict(decision='mechanism',
            question='Does the retained fixture observation address the original correction question?',
            change_criterion='A retained discriminating observation resolving the exact correction gap changes this request.'))
    else:finish(root,2,'A',parents(advice),text='Retained original A advice.',action='continue_w')
    job=consultation_return(root,2,advice,3)
    if correction_scope:
        assert job['evidence_return']==dict(kind='delivery_correction',step=2,corrections_used=1)
    settings=configuration_updates.for_job(root,job);backend=backends.selected(settings)
    intent=dict(step=3,task_ref=c.record_ref(root/'jobs/003.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        **profiles.binding(settings,job),budget_slice=budget.accept_node(root,job),
        **continuation.consultation_launch(root,job,settings=settings,backend=backend,
            profile=profiles.binding(settings,job)['native_profile']))
    record=execution.origin(root,3);accepted_budget.accept_native(root,3,record,intent)
    stamp=budget.clock_stamp()
    c.write(record/'runner-process.json',dict(pid=999971,boot_id=stamp['boot_id'],start_ticks=1,
        pgid=999971,sid=999971,ppid=1,task_ref=execution.identity(root,3,0)))
    requests=tmp_path/'owner-requests.jsonl';retry=tmp_path/'retry'
    monkeypatch.setenv('SCID_OWNER_FIXTURE',json.dumps(dict(mode=mode,requests=str(requests),retry=str(retry),
        started=started(dict(model='fixture',cwd=str(c.workspace(root,3))),thread='original-worker'))))
    monkeypatch.setattr(backends.Codex,'project_skills',lambda *args:None)
    monkeypatch.setattr(backends.Codex,'namespace_launcher',lambda *args:None)
    monkeypatch.setattr(backends.Codex,'initial_notice',lambda *args:dict(status='available',reason='controlled_fixture'))
    monkeypatch.setattr(backends.Codex,'wrap_launch',lambda self,args,facts:self.transport_args(args))
    return root,job,record,intent,session,requests,retry


def owner_start(launches,root,step,attempt):
    """The current fixture process is the runner for its direct native owner."""
    from scidiscovery.research_loop import contracts as c,execution,runtime
    record=execution.record(root,step,attempt)
    c.write(record/'runner-process.json',runtime.process_identity(os.getpid(),execution.identity(root,step,attempt)))
    launches.append((root,step,attempt))


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode,correction_scope',[
    ('stage-1',False),('stage-2',False),('stage-3',False),('foreign-thread',False),('delivered',False),
    ('stage-1',True),('stage-2',True)])
def test_native_owner_real_rpc_outcome_controls_automatic_handoff_without_replay(tmp_path,monkeypatch,mode,correction_scope):
    from scidiscovery.research_loop import (accepted_budget,continuation,contracts as c,native,native_recovery,runtime)
    from test_native_transport_stall import _transport_guard
    root,job,record,initial,session,requests,retry=owner_scene(tmp_path,monkeypatch,mode,correction_scope=correction_scope)
    originals={path:path.read_bytes() for path in (root/'jobs/001.json',root/'native-evidence/001/native-intent.json',
        root/'native-evidence/001/native-outcome.json',root/'native-evidence/001/result-identity.json',
        root/'native-evidence/002/result-identity.json',record/'native-intent.json',Path(session['path']))}
    with _transport_guard(),pytest.raises((OutputRepairRequired,RuntimeError)) as stopped:
        native.run_native(root,3)
    outcome=c.read(record/'native-outcome.json')
    assert requests.exists(),(str(stopped.value),outcome,
        (record/'native.stderr').read_text() if (record/'native.stderr').exists() else 'no native stderr')
    methods=request_methods(requests)
    assert methods.count('initialize')==1 and methods.count('thread/resume')==(mode!='stage-1')
    assert methods.count('turn/start')==(mode in {'stage-3','delivered'})
    assert 'PRIVATE_PROVIDER_BODY' not in json.dumps(outcome)
    if mode not in {'stage-1','stage-2'}:
        assert continuation._pending_consultation_handoff(initial,outcome) is None
        decision=continuation.automatic_decision(root,3)
        if mode=='delivered':
            # Completed turn without a final assistant message emits recoverable turn.incomplete
            # after positive delivery; any continuation must not replay the consultation handoff.
            assert outcome['native_failure']['category']=='incomplete'
            assert decision['action']=='continue'
        else:
            assert not native_recovery.recoverable_source(outcome)
            assert decision['action'] not in {'retry','continue'}
        assert not (record/'continuations').exists() and request_methods(requests)==methods
    else:
        assert outcome['native_failure']['submission_stage']==int(mode[-1])
        assert outcome['stop_reason']=='native_failure_event' and outcome['native_started'] is True
        assert outcome['native_thread_event'] is None and outcome['native_activity_observed'] is False
        assert continuation._pending_consultation_handoff(initial,outcome)==initial['worker_continuation']
        accepted_budget.accept_terminal(root,3,record,meter=None,unknown=True,metering=outcome['metering'])
        launches=[];monkeypatch.setattr(runtime,'start',lambda *args:owner_start(launches,*args))
        decision=continuation.automatic_decision(root,3)
        assert decision['action']=='retry' and decision['startup_retry'] is False
        intent=continuation.automatic_start(root,3,decision)
        assert intent['session']==session and intent['worker_continuation']==initial['worker_continuation']
        assert intent['budget_slice']['previous_tokens']==outcome['budget_slice']['observed_tokens']
        assert launches==[(root,3,1)]
        retry.touch()
        with _transport_guard(),pytest.raises((OutputRepairRequired,RuntimeError)) as stopped:
            native.run_native(root,3,1)
        calls=[json.loads(line) for line in requests.read_text().splitlines()]
        turns=[row for row in calls if row['method']=='turn/start']
        assert len(turns)==1 and turns[0]['params']['threadId']=='original-worker',(
            str(stopped.value),[row['method'] for row in calls],
            c.read(record/'continuations/001/native-outcome.json')
                if (record/'continuations/001/native-outcome.json').exists() else 'no successor outcome',
            (record/'continuations/001/native.stderr').read_text()
                if (record/'continuations/001/native.stderr').exists() else 'no successor stderr')
        text=''.join(row['text'] for row in turns[0]['params']['input'] if row['type']=='text')
        assert 'Retained original A advice.' in text
        assert 'inputs/parents/002/conclusion.json' in text
        if correction_scope:
            request=c.read(root/'native-evidence/002/science-output.json')['decision_request']
            assert request['question'] in text
            assert request['change_criterion'] in text
            assert job['evidence_return']['kind']=='delivery_correction'
        assert native_recovery.counters([initial,intent])['retries']==1
        assert not (record/'usage.json').exists()
        assert 3 in native.usage(root)['unknown_steps']
    assert {path:path.read_bytes() for path in originals}==originals


@pytest.mark.process_e2e
@pytest.mark.parametrize('position',['before_native_logs','before_native_launch'])
@pytest.mark.parametrize('correction_scope',[False,True])
def test_native_owner_prelaunch_interrupt_reentry_delivers_requester_advice_once(tmp_path,monkeypatch,position,correction_scope):
    from scidiscovery.research_loop import (accepted_budget,continuation,contracts as c,instance_control,native,runtime)
    from test_native_transport_stall import _transport_guard
    root,job,record,initial,session,requests,retry=owner_scene(tmp_path,monkeypatch,'delivered',correction_scope=correction_scope)
    target=dict(step=3,expected_attempt=0,native_intent_ref=dict(path=str(record/'native-intent.json')))
    if position=='before_native_logs':instance_control.request_interrupt(root,**target)
    else:
        configure=backends.Codex.configure_observation
        def interrupt_at_launch(self,*args,**kwargs):
            configure(self,*args,**kwargs)
            instance_control.request_interrupt(root,**target)
        monkeypatch.setattr(backends.Codex,'configure_observation',interrupt_at_launch)
    with _transport_guard(),pytest.raises(RuntimeError,match='before native submission'):
        native.run_native(root,3)
    outcome=c.read(record/'native-outcome.json')
    assert outcome['operator_interrupt']['position']==position and outcome['native_started'] is False
    assert not requests.exists()
    original_outcome=(record/'native-outcome.json').read_bytes()
    monkeypatch.setattr(backends.Codex,'configure_observation',configure if position=='before_native_launch' else backends.Codex.configure_observation)
    launches=[];monkeypatch.setattr(runtime,'start',lambda *args:owner_start(launches,*args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:{})
    continuation.start(root,3,after_interrupt=True,expected_attempt=0,native_intent_ref=target['native_intent_ref'])
    successor=c.read(record/'continuations/001/native-intent.json')
    assert successor['session']==session and successor['worker_continuation']==initial['worker_continuation']
    assert launches==[(root,3,1)]
    with _transport_guard(),pytest.raises((OutputRepairRequired,RuntimeError)) as stopped:
        native.run_native(root,3,1)
    assert requests.exists(),(str(stopped.value),
        c.read(record/'continuations/001/native-outcome.json')
            if (record/'continuations/001/native-outcome.json').exists() else 'no successor outcome',
        (record/'continuations/001/native.stderr').read_text()
            if (record/'continuations/001/native.stderr').exists() else 'no successor stderr')
    calls=[json.loads(line) for line in requests.read_text().splitlines()]
    turns=[row for row in calls if row['method']=='turn/start']
    assert len(turns)==1 and turns[0]['params']['threadId']=='original-worker',(
        str(stopped.value),[row['method'] for row in calls],
        c.read(record/'continuations/001/native-outcome.json')
            if (record/'continuations/001/native-outcome.json').exists() else 'no successor outcome',
        (record/'continuations/001/native.stderr').read_text()
            if (record/'continuations/001/native.stderr').exists() else 'no successor stderr')
    text=''.join(row['text'] for row in turns[0]['params']['input'] if row['type']=='text')
    assert 'Retained original A advice.' in text and 'inputs/parents/002/conclusion.json' in text
    if correction_scope:
        request=c.read(root/'native-evidence/002/science-output.json')['decision_request']
        assert request['question'] in text and request['change_criterion'] in text
    assert (record/'native-outcome.json').read_bytes()==original_outcome
    assert accepted_budget.read(root)['dispatch_count']==4
