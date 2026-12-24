"""Explicit prelaunch repair preserves one task and every consumed budget."""
import sys
import errno
from contextlib import contextmanager

import pytest

from scidiscovery.research_loop import (accepted_budget, budget, continuation,
    contracts as c, controller, execution, instance_control, native,
    native_recovery, profiles, runtime)
from scidiscovery.research_loop.native_usage import stream_binding


def stopped_outcome(**changes):
    value=dict(native_started=False,returncode=None,terminal_observed=False,
        native_activity_observed=False,thread_id=None,native_thread_event=None,
        native_failure=None,cleanup=None,stop_reason='native_metadata_unsupported',
        native_identity=dict(backend='protocol',home='/private/native',path=None,session=None),
        native_stream=dict(size_bytes=0),shared_inputs=dict(enforcement='not_started'),
        metering=dict(coverage='unknown',has_observation=False,
            tokens=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)))
    value.update(changes)
    return value


@pytest.mark.parametrize('changes',[
    dict(native_started=None),dict(native_started=True),dict(returncode=1),
    dict(thread_id='retained-thread'),dict(native_thread_event={'type':'thread.started'}),
    dict(native_activity_observed=True),dict(terminal_observed=True),
    dict(cleanup='cleanup_unknown'),dict(execution_processes={'native-process.json':{}}),
    dict(native_stream={'size_bytes':1}),dict(native_identity={'path':'/private/session'}),
    dict(stop_reason='native_error_unknown'),dict(stop_reason='wall_limit'),
    dict(metering={'has_observation':True}),dict(metering={'tokens':{'input_tokens':1}}),
])
def test_prelaunch_repair_requires_positive_non_submission(changes):
    assert native_recovery.never_started(stopped_outcome())
    assert not native_recovery.never_started(stopped_outcome(**changes))


def test_public_technical_stop_has_no_private_native_identity_or_error_prose():
    outcome=stopped_outcome(limitation='/private/credential native error secret')
    job=dict(step=4,role='W')
    projected=continuation.technical_stop_from_facts(job,outcome,
        recovery_available=True,attempt=2)
    assert projected['supported_actions']==['worker-resume']
    assert projected['expected_attempt']==2 and projected['pending_step']==4
    assert projected['reason']=='native_metadata_unsupported'
    assert '/private' not in repr(projected) and 'secret' not in repr(projected)
    assert continuation.technical_stop_from_facts(job,dict(outcome,native_started=True)) is None


def prelaunch_instance(tmp_path, *, retained_home=False, automatic_recovery=False):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Retain the same immutable scientific assignment.')
    root=tmp_path/'instance'
    policy=None
    launcher=[sys.executable,'-c','raise SystemExit(99)']
    if retained_home:
        home=tmp_path/'shared-native-home';home.mkdir()
        (home/'sentinel').write_text('public home fixture; no credentials')
        policy=dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
            output_repair=True,output_only=True,native_home=str(home))
        if automatic_recovery:
            policy['automatic_recovery']=dict(initial_backoff_seconds=0,max_backoff_seconds=0)
            # Automatic recovery is qualified only for the standard Codex
            # launcher shape. This executable is never submitted by this test.
            fake_codex=tmp_path/'codex'
            fake_codex.write_text('#!'+sys.executable+'\nraise SystemExit(99)\n')
            fake_codex.chmod(0o700)
            launcher=[str(fake_codex)]
    controller.prepare(root,objective,public,launcher,
        native_backend='codex' if retained_home else 'protocol',experiment_mode='external',
        max_tokens=1000,max_seconds=120,max_steps=5,model='no-model',reasoning_effort='high',
        search_policy=None,exploration_order_version=None,resume_policy=policy,
        node_budget_policy={role:dict(max_observed_tokens=100,max_seconds=20)
            for role in 'HWAE'})
    job=c.build_job(root,1,'H',[])
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','fixture_prelaunch')
    settings=c.settings(root,job)
    intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        **profiles.binding(settings,job),budget_slice=budget.accept_node(root,job))
    record=execution.origin(root,1)
    accepted_budget.accept_native(root,1,record,intent)
    retain_stop(root,record,intent)
    return root,job,record


def retain_stop(root,record,intent):
    record.mkdir(parents=True,exist_ok=True)
    (record/'native.jsonl').write_bytes(b'')
    binding=(c.record_ref(record/'native-intent.json') if intent.get('attempt') else
        c.record_ref(root/'jobs/001.json'))
    c.write(record/'runner-process.json',dict(task_ref=binding,
        boot_id=budget.clock_stamp()['boot_id'],pid=2_000_000_000,start_ticks=1,
        pgid=2_000_000_000,sid=2_000_000_000,ppid=1))
    job=c.read(root/'jobs/001.json')
    report=budget.node_report(root,job,intent,
        dict(input_tokens=0,cached_input_tokens=0,output_tokens=0))
    report['usage_observed']=False
    c.write(record/'native-outcome.json',stopped_outcome(
        native_stream=stream_binding(record/'native.jsonl'),budget_slice=report,
        usage=native.usage(root)))


@pytest.mark.parametrize('retained_home', [False, True])
def test_explicit_prelaunch_replacement_is_same_job_and_cumulative_without_zero_meter(tmp_path,monkeypatch,retained_home):
    root,job,first=prelaunch_instance(tmp_path,retained_home=retained_home)
    with pytest.raises(continuation.ResumeUnavailable,match='worker_resume_terminal_ineligible'):
        continuation._eligible_original(root,1,[first])
    before={name:(first/name).read_bytes() for name in
        ('native-intent.json','native-outcome.json','native.jsonl','runner-process.json')}
    launches=[]
    def start(root,step,attempt=0):
        launches.append(attempt)
        record=execution.record(root,step)
        retain_stop(root,record,c.read(record/'native-intent.json'))
    monkeypatch.setattr(runtime,'start',start)
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
    assert continuation.start(root,1,expected_attempt=0)==dict(collected=True)
    second=execution.record(root,1)
    saved=c.read(second/'native-intent.json')
    assert saved['continuation_kind']=='technical_restart' and 'session' not in saved
    expected_home=tmp_path/'shared-native-home' if retained_home else root/'native-homes/001/context-001'
    assert saved['native_home']==str(expected_home)
    assert saved.get('native_home_mode')==('retained' if retained_home else None)
    assert saved['task_ref']==c.record_ref(root/'jobs/001.json')
    assert saved['technical_restart']['source_attempt']==0
    assert saved['budget_slice']['previous_seconds']>=c.read(first/'native-outcome.json')['budget_slice']['advance_seconds']
    assert saved['budget_slice']['previous_tokens']==0 and budget.used_steps(root)==2
    assert native.usage(root)['unknown_steps']==[1]
    assert not (first/'usage.json').exists() and not (second/'usage.json').exists()
    assert all((first/name).read_bytes()==data for name,data in before.items())
    # Repeating the exact source attempt only collects its accepted replacement.
    continuation.start(root,1,expected_attempt=0)
    assert launches==[1] and len(execution.records(root,1))==2
    # A distinct explicit repair can address another proven prelaunch failure.
    continuation.start(root,1,expected_attempt=1)
    assert launches==[1,2] and budget.used_steps(root)==3
    assert execution.validate_records(root,1)==execution.records(root,1)
    if retained_home:
        assert execution.home(root,1,2)==expected_home
        assert (expected_home/'sentinel').read_text()=='public home fixture; no credentials'


@pytest.mark.parametrize('block',['running','native_process','paused','steps','activity','accounting'])
def test_prelaunch_recovery_rechecks_original_liveness_and_current_gates(tmp_path,monkeypatch,block):
    root,job,first=prelaunch_instance(tmp_path)
    if block=='running':monkeypatch.setattr(runtime,'process_matches',lambda *args:True)
    elif block=='native_process':c.write(first/'native-process.json',{})
    elif block=='paused':c.write(root/'pause.request',dict(reason='operator pause'))
    elif block=='steps':monkeypatch.setattr(budget,'used_steps',lambda *args,**kwargs:5)
    elif block=='accounting':
        value=c.read(first/'native-outcome.json')
        value['budget_slice']['observed_tokens']=99
        c.write(first/'native-outcome.json',value)
    else:(first/'science-output.json').write_text('{}')
    launches=[];monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
    with pytest.raises(ValueError):continuation.start(root,1,expected_attempt=0)
    assert not launches and len(execution.records(root,1))==1
    if block=='accounting':
        with pytest.raises(ValueError):continuation.technical_stop(root,job,first,c.read(first/'native-outcome.json'))
    else:
        stop=continuation.technical_stop(root,job,first,c.read(first/'native-outcome.json'))
        assert stop['recovery_available'] is False and stop['supported_actions']==[]


def test_status_projects_exact_prelaunch_action_without_accepting_inventory(tmp_path,monkeypatch):
    root,job,first=prelaunch_instance(tmp_path)
    monkeypatch.setattr(c,'accept_current_inventory',lambda *args:pytest.fail('status reaccepted science'))
    before=(first/'native-outcome.json').read_bytes()
    status=instance_control.status(root,live_feedback=False)
    assert status['technical_stop']['recovery_available'] is True
    assert status['technical_stop']['expected_attempt']==0
    assert status['pending_step']==1 and status['pending_role']=='H'
    assert (first/'native-outcome.json').read_bytes()==before


@pytest.mark.parametrize('failure',['popen','attach_timeout','wrong_identity','dead_identity'])
def test_watchdog_prelaunch_failure_publishes_actionable_original(tmp_path,monkeypatch,failure):
    root,job,record=prelaunch_instance(tmp_path)
    for name in ('native-outcome.json','native.jsonl','runner-process.json'):
        (record/name).unlink()
    binding=c.record_ref(root/'jobs/001.json')
    identity=dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
        pid=2_000_000_000,start_ticks=1,pgid=2_000_000_000,sid=2_000_000_000,ppid=1)
    monkeypatch.setattr(runtime,'_subreaper',lambda:None)
    monkeypatch.setattr(runtime,'process_identity',lambda *args:identity)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(runtime,'_complete_clock',lambda *args:None)
    monkeypatch.setattr(native,'run_native',lambda *args:pytest.fail('native owner called before watchdog attached'))
    if failure=='attach_timeout':
        clock=iter([0,6]);monkeypatch.setattr(runtime.time,'monotonic',lambda:next(clock,6))
    def spawn(*args):
        if failure=='popen':raise OSError(errno.EAGAIN,'fixture process capacity')
        if failure!='attach_timeout':
            c.write(record/'watchdog-process.json',dict(identity,
                task_ref={'path':'/wrong/task'} if failure=='wrong_identity' else binding))
    monkeypatch.setattr(runtime,'_spawn',spawn)
    runtime._run(root,1)
    outcome=c.native_outcome(record)
    assert outcome['stop_reason']==('watchdog_launch_failed' if failure=='popen' else 'watchdog_attach_failed')
    assert native_recovery.never_started(outcome)
    assert outcome['technical_diagnostic']['original_call_state']=='not_submitted'
    assert outcome['budget_slice']['usage_observed'] is False
    assert not (record/'usage.json').exists() and not (record/'native-process.json').exists()
    # An invalid watchdog original stays present for diagnosis; ordinary
    # restart still qualifies the runner and no-submission facts directly.
    stop=continuation.technical_stop(root,job,record,outcome)
    assert stop['supported_actions']==['worker-resume'] and stop['expected_attempt']==0


def test_prelaunch_owner_proof_qualifies_exact_original_for_same_scope_reentry(tmp_path,monkeypatch):
    root,job,record=prelaunch_instance(tmp_path)
    intent=c.read(record/'native-intent.json')
    outcome=c.native_outcome(record)
    binding=c.record_ref(root/'jobs/001.json')
    monkeypatch.setattr(runtime,'process_identity',lambda *args:(_ for _ in ()).throw(ProcessLookupError(errno.ESRCH,'absent')))
    proof=continuation._owner_interruption_proof(record,binding,outcome,budget.clock_stamp(),intent=intent)
    assert proof['kind']=='owner_cleanup' and proof['groups_absent'] is True
    assert proof['outcome_ref']==c.record_ref(record/'native-outcome.json')
    (record/'native.jsonl').write_bytes(b'unexpected original activity')
    with pytest.raises(ValueError,match='Original native stream changed'):
        continuation._owner_interruption_proof(record,binding,outcome,budget.clock_stamp(),intent=intent)


@pytest.mark.parametrize('failure',['popen','argument_context'])
def test_native_launch_error_requires_direct_popen_non_submission(tmp_path,monkeypatch,failure):
    from scidiscovery.research_loop import backends, shared_input_views
    root,job,record=prelaunch_instance(tmp_path)
    (record/'native-outcome.json').unlink();(record/'native.jsonl').unlink()
    # Only replace the readonly namespace wrapper in this source fixture. All
    # original launch admission, outcome publication and recovery gates run.
    monkeypatch.setattr(backends.Protocol,'load_launch_facts',lambda *args,**kwargs:{})
    monkeypatch.setattr(backends.Protocol,'wrap_launch',lambda self,args,facts:args)
    @contextmanager
    def arguments(args):
        if failure=='argument_context':raise OSError(errno.EAGAIN,'fixture argument preparation')
        yield args,()
    monkeypatch.setattr(shared_input_views,'popen_arguments',arguments)
    calls=[]
    def popen(*args,**kwargs):
        calls.append(args)
        raise OSError(errno.EAGAIN,'fixture process capacity')
    monkeypatch.setattr(native.subprocess,'Popen',popen)
    with pytest.raises(OSError,match='fixture'):
        native.run_native(root,1)
    outcome=c.native_outcome(record)
    if failure=='popen':
        assert len(calls)==1 and outcome['stop_reason']=='native_launch_failed'
        assert native_recovery.never_started(outcome)
        assert outcome['technical_diagnostic']['original_call_state']=='not_submitted'
        monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
        assert continuation.technical_stop(root,job,record,outcome)['supported_actions']==['worker-resume']
        launches=[]
        monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
        monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
        assert continuation.start(root,1,expected_attempt=0)==dict(collected=True)
        replacement=c.read(execution.record(root,1)/'native-intent.json')
        assert replacement['continuation_kind']=='technical_restart'
        assert replacement['budget_slice']['previous_seconds']>=outcome['budget_slice']['advance_seconds']
        assert budget.used_steps(root)==2 and not (record/'usage.json').exists()
    else:
        assert calls==[] and outcome['stop_reason']=='native_error_unknown'
        assert not native_recovery.never_started(outcome)


def warm_repair_instance(tmp_path):
    root,job,first=prelaunch_instance(tmp_path,retained_home=True)
    original=c.read(first/'native-intent.json')
    home=tmp_path/'shared-native-home'
    transcript=home/'sessions/original.jsonl';transcript.parent.mkdir()
    transcript.write_bytes(b'opaque native original\n')
    info=transcript.stat()
    session=dict(source='native_metadata_hooks',thread_id='retained-source-only',
        home=str(home),workspace=str(c.workspace(root,1)),path=str(transcript),
        identity=[info.st_dev,info.st_ino],offset=info.st_size)
    meter=dict(input_tokens=5,cached_input_tokens=0,output_tokens=2)
    c.write(first/'usage.json',meter)
    report=budget.node_report(root,job,original,meter);report['usage_observed']=True
    value=c.native_outcome(first)
    value.update(native_started=True,returncode=0,terminal_observed=True,
        cleanup='observed_group_cleaned',stop_reason=None,output_status='missing',
        thread_id=session['thread_id'],native_backend='codex',
        native_identity=dict(home=str(home),path=str(transcript),session=session),
        native_thread_event=dict(type='thread.started',thread_id=session['thread_id']),
        budget_slice=report,usage=dict(unknown_steps=[]),
        metering=dict(coverage='terminal',has_observation=True,tokens=meter,
            reporting_delay_unmeasured=False,inflight_usage_unknown=False))
    c.write(first/'native-outcome.json',value)
    accepted_budget.accept_terminal(root,1,first,meter=meter,unknown=False,metering=value['metering'])
    request=continuation.output_request(root,1,first,inventory=None,source_attempt=0)
    repair=first/'continuations/001'
    intent=dict(step=1,attempt=1,continuation_kind='repair',context_mode='same_session',
        task_ref=c.record_ref(root/'jobs/001.json'),
        root_intent_ref=c.record_ref(first/'native-intent.json'),previous=execution.proof(first),
        budget_slice=budget.accept_continuation(root,job,[first]),output_repair=request,
        session=session,**profiles.binding(c.settings(root,job),job))
    accepted_budget.accept_native(root,1,repair,intent)
    return root,job,first,repair,transcript


@pytest.mark.parametrize('failure',['direct_session','repair_session'])
def test_runner_missing_warm_session_publishes_recoverable_same_scope_original(
        tmp_path,monkeypatch,failure):
    root,job,first,record,transcript=warm_repair_instance(tmp_path)
    originals={path:path.read_bytes() for path in (first/'native-intent.json',
        first/'native-outcome.json',first/'usage.json',record/'native-intent.json')}
    transcript.unlink()
    binding=c.record_ref(record/'native-intent.json')
    identity=dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
        pid=2_000_000_000,start_ticks=1,pgid=2_000_000_000,sid=2_000_000_000,ppid=1)
    monkeypatch.setattr(runtime,'_subreaper',lambda:None)
    monkeypatch.setattr(runtime,'process_identity',lambda *args:identity)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:True)
    monkeypatch.setattr(runtime,'_complete_clock',lambda *args:None)
    monkeypatch.setattr(runtime,'_spawn',lambda *args:c.write(record/'watchdog-process.json',identity))
    monkeypatch.setattr(native.subprocess,'Popen',lambda *args,**kwargs:pytest.fail('submitted missing session'))
    original_validate_repair=continuation.validate_repair
    if failure=='repair_session':
        def validate_repair(*args,**kwargs):
            # The real session consumer wraps this exact optional-file failure.
            continuation.session(root,1,first,home=transcript.parents[1])
        monkeypatch.setattr(continuation,'validate_repair',validate_repair)
    with pytest.raises((FileNotFoundError,continuation.ResumeUnavailable)):
        runtime._run(root,1,1)
    outcome=c.native_outcome(record)
    assert outcome['stop_reason']=='native_resume_session_unavailable'
    assert native_recovery.never_started(outcome)
    assert outcome['technical_diagnostic']['original_call_state']=='not_submitted'
    assert outcome['technical_diagnostic']['code']=='resume_identity_unavailable'
    assert outcome['thread_id'] is None and outcome['native_identity']==dict(path=None,session=None)
    assert outcome['native_stream']==stream_binding(record/'native.jsonl')
    assert (record/'native.jsonl').read_bytes()==b''
    assert not (record/'usage.json').exists() and not (record/'native-process.json').exists()
    # Let recovery validate the actual accepted repair, not the injected race.
    monkeypatch.setattr(continuation,'validate_repair',original_validate_repair)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(runtime,'process_identity',lambda *args:(_ for _ in ()).throw(
        ProcessLookupError(errno.ESRCH,'absent')))
    stop=instance_control.status(root,live_feedback=False)['technical_stop']
    assert stop['supported_actions']==['worker-resume'] and stop['after_interrupt'] is True
    assert stop['new_context'] is True and stop['expected_attempt']==1
    launches=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
    steps_before=budget.used_steps(root)
    assert continuation.start(root,1,after_interrupt=True,new_context=True,expected_attempt=1,
        native_intent_ref=stop['native_intent_ref'])==dict(collected=True)
    successor=c.read(execution.record(root,1)/'native-intent.json')
    assert successor['continuation_kind']=='reentry' and successor['context_mode']=='new_context'
    assert successor['output_repair']==c.read(record/'native-intent.json')['output_repair']
    assert successor.get('session') is None and successor['budget_slice']['previous_tokens']==7
    assert successor['budget_slice']['previous_seconds']>=outcome['budget_slice']['advance_seconds']
    assert launches==[(root,1,2)] and budget.used_steps(root)==steps_before
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    assert execution.validate_records(root,1)==[first,record,execution.record(root,1)]


@pytest.mark.parametrize('failure',['binding','metadata','immutable_source'])
def test_resume_preflight_keeps_immutable_validation_failures_unsealed(tmp_path,monkeypatch,failure):
    from scidiscovery.research_loop import backends
    from scidiscovery.research_loop.native_usage import MetadataUnavailable
    root,job,first,record,transcript=warm_repair_instance(tmp_path)
    if failure=='immutable_source':
        (first/'usage.json').unlink()
        def invalid(*args,**kwargs):raise FileNotFoundError('immutable repair original')
        monkeypatch.setattr(continuation,'validate_repair',invalid)
    else:
        def invalid(*args,**kwargs):
            if failure=='binding':raise ValueError('Original native session binding changed')
            raise MetadataUnavailable('worker_resume_metadata_unavailable')
        monkeypatch.setattr(backends.Codex,'validate_resume_session',invalid)
    with pytest.raises((ValueError,FileNotFoundError)):
        native.run_native(root,1,1)
    assert not (record/'native-outcome.json').exists()
    assert not (record/'native.jsonl').exists()


@pytest.mark.parametrize('format_fallback',[False,True])
def test_accepted_automatic_missing_session_stops_before_submission_and_reenters_cold(
        tmp_path,monkeypatch,format_fallback):
    from scidiscovery.research_loop import backends
    root,job,first=prelaunch_instance(tmp_path,retained_home=True,automatic_recovery=True)
    from scidiscovery.research_loop import session_store
    home=session_store.prepare_codex(c.settings(root)['codex_store'])
    transcript=home/'sessions/original.jsonl'
    transcript.write_bytes(b'opaque native original\n')
    binding=stream_binding(transcript)
    session=dict(source='native_metadata_hooks',thread_id='retained-source-only',
        home=str(home),workspace=str(c.workspace(root,1)),path=str(transcript),
        identity=binding['identity'],offset=binding['size_bytes'])
    meter=dict(input_tokens=5,cached_input_tokens=0,output_tokens=2)
    c.write(first/'usage.json',meter)
    original=c.read(first/'native-intent.json')
    report=budget.node_report(root,job,original,meter);report['usage_observed']=True
    failure=native_recovery.classify(dict(type='turn.failed',error=dict(
        code='invalid_json_schema',status=400,param='response_format')) if format_fallback else
        dict(type='turn.failed',code='connection_error'))
    c.write(first/'native-process.json',c.read(first/'runner-process.json'))
    value=c.native_outcome(first)
    value.update(native_started=True,returncode=1,terminal_observed=False,
        cleanup='observed_group_cleaned',stop_reason='native_failure_event',native_failure=failure,
        native_format_rejected=format_fallback,thread_id=session['thread_id'],native_backend='codex',
        native_identity=dict(home=str(home),path=None if format_fallback else str(transcript),session=session),
        native_thread_event=dict(type='thread.started',thread_id=session['thread_id']),
        budget_slice=report,metering=dict(coverage='unknown',has_observation=True,tokens=meter),
        execution_processes={name:c.record_ref(first/name)
            for name in ('runner-process.json','native-process.json')})
    c.write(first/'native-outcome.json',value)
    accepted_budget.accept_terminal(root,1,first,meter=meter,unknown=True,metering=value['metering'])
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    decision=continuation.automatic_decision(root,1)
    assert decision['action']=='retry' and decision['startup_retry'] is False,decision
    assert bool(decision.get('format_fallback')) is format_fallback
    accepted=continuation.automatic_start(root,1,decision)
    record=execution.record(root,1)
    assert accepted['session']==session and accepted['continuation_kind']=='automatic_recovery'
    originals={path:path.read_bytes() for path in (first/'native-intent.json',
        first/'native-outcome.json',first/'usage.json',record/'native-intent.json')}
    transcript.unlink()
    identity=dict(task_ref=c.record_ref(record/'native-intent.json'),
        boot_id=budget.clock_stamp()['boot_id'],pid=2_000_000_000,start_ticks=1,
        pgid=2_000_000_000,sid=2_000_000_000,ppid=1)
    monkeypatch.setattr(runtime,'_subreaper',lambda:None)
    monkeypatch.setattr(runtime,'process_identity',lambda *args:identity)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:True)
    monkeypatch.setattr(runtime,'_complete_clock',lambda *args:None)
    monkeypatch.setattr(runtime,'_spawn',lambda *args:c.write(record/'watchdog-process.json',identity))
    monkeypatch.setattr(native.subprocess,'Popen',lambda *args,**kwargs:pytest.fail('submitted missing session'))
    with pytest.raises(FileNotFoundError):
        runtime._run(root,1,1)
    stopped=c.native_outcome(record)
    assert stopped['stop_reason']=='native_resume_session_unavailable'
    assert native_recovery.never_started(stopped)
    assert stopped['technical_diagnostic']['original_call_state']=='not_submitted'
    assert stopped['native_stream']==stream_binding(record/'native.jsonl')
    assert (record/'native.jsonl').read_bytes()==b''
    assert stopped['native_identity']==dict(path=None,session=None) and stopped['thread_id'] is None
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(runtime,'process_identity',lambda *args:(_ for _ in ()).throw(
        ProcessLookupError(errno.ESRCH,'absent')))
    stop=instance_control.status(root,live_feedback=False)['technical_stop']
    assert stop['supported_actions']==['worker-resume'] and stop['new_context'] is True
    launches=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
    steps_before=budget.used_steps(root)
    assert continuation.start(root,1,after_interrupt=True,new_context=True,expected_attempt=1,
        native_intent_ref=stop['native_intent_ref'])==dict(collected=True)
    successor=execution.record(root,1)
    resumed=c.read(successor/'native-intent.json')
    assert resumed['continuation_kind']=='reentry' and resumed['context_mode']=='new_context'
    assert resumed.get('session') is None and resumed['budget_slice']['previous_tokens']==7
    assert resumed['budget_slice']['previous_seconds']>=stopped['budget_slice']['advance_seconds']
    assert launches==[(root,1,2)] and budget.used_steps(root)==steps_before
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    monkeypatch.setattr(backends.Codex,'validate_resume_session',lambda *args:
        pytest.fail('historical validation reopened mutable session'))
    assert execution.validate_records(root,1)==[first,record,successor]
    with pytest.raises(ValueError,match='requires its exact accepted original intent'):
        continuation.validate_automatic(root,1,accepted,check_current_session=False)
    changed=dict(accepted,session=dict(session,workspace='different-workspace'))
    with pytest.raises(ValueError,match='changed its accepted original intent'):
        continuation.validate_automatic(root,1,changed,accepted_intent=accepted,check_current_session=False)
    changed_source=c.read(first/'native-outcome.json')
    malformed=dict(session);malformed.pop('source')
    changed_source['native_identity']=dict(changed_source['native_identity'],session=malformed)
    c.write(first/'native-outcome.json',changed_source)
    with pytest.raises(ValueError,match='changed its original session'):
        execution.validate_records(root,1)
    (first/'native-outcome.json').write_bytes(originals[first/'native-outcome.json'])
    assert execution.validate_records(root,1)==[first,record,successor]


def test_prelaunch_output_repair_reenters_exact_accepted_scope(tmp_path,monkeypatch):
    root,job,first=prelaunch_instance(tmp_path,retained_home=True)
    original=c.read(first/'native-intent.json')
    meter=dict(input_tokens=5,cached_input_tokens=0,output_tokens=2)
    c.write(first/'usage.json',meter)
    report=budget.node_report(root,job,original,meter);report['usage_observed']=True
    value=c.native_outcome(first)
    value.update(native_started=True,returncode=0,terminal_observed=True,
        cleanup='observed_group_cleaned',stop_reason=None,output_status='missing',
        budget_slice=report,usage=dict(unknown_steps=[]),
        metering=dict(coverage='terminal',has_observation=True,tokens=meter,
            reporting_delay_unmeasured=False,inflight_usage_unknown=False))
    c.write(first/'native-outcome.json',value)
    accepted_budget.accept_terminal(root,1,first,meter=meter,unknown=False,metering=value['metering'])
    request=continuation.output_request(root,1,first,inventory=None,source_attempt=0)
    anchor=budget.accept_continuation(root,job,[first])
    repair=first/'continuations/001'
    intent=dict(step=1,attempt=1,continuation_kind='repair',context_mode='same_session',
        task_ref=c.record_ref(root/'jobs/001.json'),
        root_intent_ref=c.record_ref(first/'native-intent.json'),previous=execution.proof(first),
        budget_slice=anchor,output_repair=request,
        session=dict(thread_id='retained-source-only',home=str(root/'native-homes/001')),
        **profiles.binding(c.settings(root,job),job))
    accepted_budget.accept_native(root,1,repair,intent)
    retain_stop(root,repair,intent)
    outcome=c.native_outcome(repair)
    originals={path:path.read_bytes() for path in (first/'native-intent.json',first/'native-outcome.json',
        first/'usage.json',repair/'native-intent.json',repair/'native-outcome.json',repair/'native.jsonl')}
    stop=continuation.technical_stop(root,job,repair,outcome)
    assert stop['supported_actions']==['worker-resume'] and stop['after_interrupt'] is True
    assert stop['expected_attempt']==1 and stop['new_context'] is True
    assert stop['native_intent_ref']==c.record_ref(repair/'native-intent.json')
    launches=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
    steps_before=budget.used_steps(root)
    dispatches_before=accepted_budget.read(root)['dispatch_count']
    assert continuation.start(root,1,after_interrupt=True,expected_attempt=1,new_context=True,
        native_intent_ref=stop['native_intent_ref'])==dict(collected=True)
    successor=execution.record(root,1)
    resumed=c.read(successor/'native-intent.json')
    assert resumed['continuation_kind']=='reentry' and resumed['output_repair']==request
    assert resumed.get('work_repair') is None and resumed.get('technical_restart') is None
    assert resumed['scope_source_ref']==c.record_ref(repair/'native-intent.json')
    assert resumed['budget_slice']['previous_tokens']==7
    assert resumed['budget_slice']['previous_seconds']>=outcome['budget_slice']['advance_seconds']
    assert launches==[(root,1,2)] and budget.used_steps(root)==steps_before
    assert accepted_budget.read(root)['dispatch_count']==dispatches_before+1
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    assert not (repair/'usage.json').exists()
    assert execution.validate_records(root,1)==[first,repair,successor]


def test_prelaunch_accepted_reentry_keeps_submitted_prefix_and_consumed_budgets(tmp_path,monkeypatch):
    root,job,first=prelaunch_instance(tmp_path)
    outcome=c.native_outcome(first)
    outcome.update(native_started=True,returncode=1,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event',native_failure=native_recovery.classify(
            dict(type='turn.failed',code='connection_error')))
    c.write(first/'native-outcome.json',outcome)
    originals={path:path.read_bytes() for path in (first/'native-intent.json',first/'native-outcome.json')}
    launches=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launches.append(args))
    continuation.reenter(root,1,explicit=True,expected_attempt=0,
        native_intent_ref=c.record_ref(first/'native-intent.json'),new_context=True)
    failed=execution.record(root,1)
    accepted=c.read(failed/'native-intent.json')
    retain_stop(root,failed,accepted)
    stopped=c.native_outcome(failed)
    stop=continuation.technical_stop(root,job,failed,stopped)
    assert stop['supported_actions']==['worker-resume'] and stop['after_interrupt'] is True
    assert stop['expected_attempt']==1 and stop['new_context'] is True
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:dict(collected=True))
    steps_before=budget.used_steps(root)
    dispatches_before=accepted_budget.read(root)['dispatch_count']
    assert continuation.start(root,1,after_interrupt=True,expected_attempt=1,new_context=True,
        native_intent_ref=stop['native_intent_ref'])==dict(collected=True)
    successor=execution.record(root,1)
    resumed=c.read(successor/'native-intent.json')
    assert resumed['continuation_kind']=='reentry' and resumed.get('technical_restart') is None
    assert resumed['budget_slice']['previous_tokens']==accepted['budget_slice']['previous_tokens']
    assert resumed['budget_slice']['previous_seconds']>=stopped['budget_slice']['advance_seconds']
    assert launches==[(root,1,1),(root,1,2)] and budget.used_steps(root)==steps_before
    assert accepted_budget.read(root)['dispatch_count']==dispatches_before+1
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    assert native.usage(root)['unknown_steps']==[1]
    assert not (first/'usage.json').exists() and not (failed/'usage.json').exists()
    assert execution.validate_records(root,1)==[first,failed,successor]


@pytest.mark.parametrize('wrong',['task_ref','reused_pid'])
def test_explicit_group_cleanup_never_signals_a_wrong_or_reused_owner(monkeypatch,wrong):
    monkeypatch.setattr(runtime.host_clock,'boot_id',lambda:'original-boot')
    owner=dict(task_ref='exact-operation',boot_id='original-boot',pid=1234567,
        start_ticks=20,pgid=1234567,sid=1234567,ppid=1,state='R')
    members=[dict(owner,start_ticks=99)]
    monkeypatch.setattr(runtime,'_observed_group_members',lambda identity:members)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(runtime.os,'kill',lambda *args:pytest.fail('signalled an unbound/reused PID'))
    key='different-operation' if wrong=='task_ref' else 'exact-operation'
    assert runtime.stop_bound_group(owner,key)=='cleanup_unknown'


def test_explicit_group_cleanup_retains_unconfirmed_original_cleanup(monkeypatch):
    monkeypatch.setattr(runtime.host_clock,'boot_id',lambda:'original-boot')
    owner=dict(task_ref='exact-operation',boot_id='original-boot',pid=1234567,
        start_ticks=20,pgid=1234567,sid=1234567,ppid=1,state='R')
    live=[True];signals=[]
    monkeypatch.setattr(runtime,'_observed_group_members',lambda identity:[owner])
    monkeypatch.setattr(runtime,'process_matches',lambda *args:live[0])
    def signal(pid,number):
        signals.append((pid,number));live[0]=False
    monkeypatch.setattr(runtime.os,'kill',signal)
    monkeypatch.setattr(runtime,'_cleanup_current_group',lambda identity:'cleanup_unknown')
    assert runtime.stop_bound_group(owner,'exact-operation')=='cleanup_unknown'
    assert signals==[(owner['pid'],runtime.signal.SIGTERM)]


@pytest.mark.parametrize('bad',['none','job','cleanup'])
def test_held_repair_cleanup_is_an_explicit_exact_owner_mutation(tmp_path,monkeypatch,bad):
    from scidiscovery.research_loop import control_operations
    root,job,first=prelaunch_instance(tmp_path)
    operation_id='1'*32
    operation=dict(operation_id=operation_id,kind='controller',sequence=1,status='running',
        action=dict(kind='worker_resume',step=1,expected_attempt=0,
            job_ref=c.record_ref(root/'jobs/001.json')),
        process=dict(task_ref=operation_id,boot_id='same-boot',pid=1234567,
            start_ticks=1,pgid=1234567,sid=1234567,ppid=1))
    if bad=='job':operation['action']['job_ref']=dict(path='/different/jobs/001.json')
    c.write(root/'host-control/operations'/f'{operation_id}.json',operation)
    c.write(first/'watchdog-process.json',c.read(first/'runner-process.json'))
    before=(first/'native-outcome.json').read_bytes()
    pauses=[];stops=[]
    monkeypatch.setattr(instance_control,'request_pause',lambda selected:pauses.append(selected))
    def stop(identity,binding):
        stops.append(binding)
        if binding != operation_id:
            probe=control_operations.os.open(root/'host-run.lock',control_operations.os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    control_operations.fcntl.flock(probe,
                        control_operations.fcntl.LOCK_EX|control_operations.fcntl.LOCK_NB)
            finally:control_operations.os.close(probe)
        return 'cleanup_unknown' if bad=='cleanup' else 'observed_group_cleaned'
    monkeypatch.setattr(runtime,'stop_bound_group',stop)
    result=control_operations.stop_held_recovery(root,held_operation_id=operation_id,
        active_operation_id=operation_id)
    assert result['cleanup_confirmed'] is (bad=='none')
    assert (first/'native-outcome.json').read_bytes()==before
    if bad=='job':assert pauses==stops==[]
    else:
        assert pauses==[root] and stops[0]==operation_id
        assert result['status']==('held_recovery_stopped' if bad=='none' else 'cleanup_unknown')


def test_held_cleanup_does_not_read_or_signal_a_new_controller_node(tmp_path,monkeypatch):
    from scidiscovery.research_loop import control_operations
    root,job,first=prelaunch_instance(tmp_path)
    operation_id='1'*32
    c.write(root/'host-control/operations'/f'{operation_id}.json',dict(
        operation_id=operation_id,kind='controller',sequence=1,status='running',
        action=dict(kind='worker_resume',step=1,expected_attempt=0,
            job_ref=c.record_ref(root/'jobs/001.json')),
        process=dict(task_ref=operation_id,boot_id='same-boot',pid=1234567,
            start_ticks=1,pgid=1234567,sid=1234567,ppid=1)))
    monkeypatch.setattr(instance_control,'request_pause',lambda *args:None)
    monkeypatch.setattr(accepted_budget,'read',lambda *args:pytest.fail('read a later owner node without its writer fence'))
    replacement=[];stops=[]
    def old_controller_stopped(identity,binding):
        stops.append(binding)
        # A different explicit controller wins the released writer before old
        # cleanup can inspect current native state. No real process is killed.
        descriptor=control_operations.os.open(root/'host-run.lock',
            control_operations.os.O_CREAT|control_operations.os.O_RDWR,0o600)
        control_operations.fcntl.flock(descriptor,control_operations.fcntl.LOCK_EX|control_operations.fcntl.LOCK_NB)
        replacement.append(descriptor)
        return 'observed_group_cleaned'
    monkeypatch.setattr(runtime,'stop_bound_group',old_controller_stopped)
    try:
        result=control_operations.stop_held_recovery(root,held_operation_id=operation_id,
            active_operation_id=operation_id)
    finally:
        for descriptor in replacement:control_operations.os.close(descriptor)
    assert stops==[operation_id]
    assert result['status']=='cleanup_unknown' and result['cleanup_confirmed'] is False


@pytest.mark.parametrize('situation',['none','accepted_race','unbound_owner','busy'])
def test_no_replacement_confirmation_requires_fenced_originals(tmp_path,monkeypatch,situation):
    from scidiscovery.research_loop import control_operations
    root,job,first=prelaunch_instance(tmp_path)
    c.write(first/'watchdog-process.json',c.read(first/'runner-process.json'))
    descriptor=control_operations.os.open(root/'host-run.lock',
        control_operations.os.O_CREAT|control_operations.os.O_RDWR,0o600)
    if situation=='busy':
        control_operations.fcntl.flock(descriptor,
            control_operations.fcntl.LOCK_EX|control_operations.fcntl.LOCK_NB)
    if situation in {'accepted_race','unbound_owner'}:
        operation_id='1'*32
        action=(dict(kind='worker_resume',step=1,expected_attempt=0,
            job_ref=c.record_ref(root/'jobs/001.json')) if situation=='accepted_race' else dict(kind='continue'))
        c.write(root/'host-control/operations'/f'{operation_id}.json',dict(
            operation_id=operation_id,kind='controller',sequence=1,status='accepted',action=action))
    pauses=[]
    monkeypatch.setattr(instance_control,'request_pause',lambda selected:pauses.append(selected))
    monkeypatch.setattr(runtime,'stop_bound_group',lambda *args:pytest.fail('confirmation signalled a process'))
    def stopped(identity,binding):
        probe=control_operations.os.open(root/'host-run.lock',control_operations.os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                control_operations.fcntl.flock(probe,
                    control_operations.fcntl.LOCK_EX|control_operations.fcntl.LOCK_NB)
        finally:control_operations.os.close(probe)
        return True
    monkeypatch.setattr(runtime,'bound_group_stopped',stopped)
    try:
        result=control_operations.confirm_no_held_recovery(root,
            goal_id=c.settings(root)['goal_id'],step=1,expected_attempt=0)
    finally:control_operations.os.close(descriptor)
    assert result['cleanup_confirmed'] is (situation=='none')
    assert result['no_replacement'] is (situation=='none')
    assert pauses==([] if situation=='busy' else [root])


@pytest.mark.parametrize('attempt,situation',[
    (0,'clean'), (0,'running'), (0,'missing'), (0,'uncleaned'), (0,'replacement'),
    (0,'receipt_changed'), (0,'unbound'), (0,'watchdog_running'), (0,'bridge_running'),
    (0,'unknown_started'), (0,'watchdog_missing'), (0,'bridge_missing'),
    (0,'watchdog_untracked'), (0,'bridge_untracked'),
    (0,'watchdog_changed'), (0,'bridge_changed'), (0,'unknown_failure'),
    (0,'unknown_terminal'),
    (0,'boolean_returncode'), (0,'empty_stop'), (0,'nonstring_stop'),
    (0,'duplicate_identity'), (1,'clean'), (1,'unbound'),
])
def test_native_failure_no_replacement_confirmation_requires_stopped_bound_originals(
        tmp_path,monkeypatch,attempt,situation):
    # Attempt selects the record and its binding, then shares the same stopped
    # process proof. A continuation must reject its valid original job binding.
    from scidiscovery.research_loop import control_operations
    root,job,record=prelaunch_instance(tmp_path)
    if attempt:
        monkeypatch.setattr(runtime,'start',lambda instance,step,number=0:
            retain_stop(instance,execution.record(instance,step,number),
                c.read(execution.record(instance,step,number)/'native-intent.json')))
        monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:{})
        continuation.start(root,1,expected_attempt=0)
        record=execution.record(root,1,attempt)
    binding=(c.record_ref(root/'jobs/001.json') if attempt==0
        else c.record_ref(record/'native-intent.json'))
    for offset,name in enumerate(('runner-process.json','native-process.json',
            'watchdog-process.json','bridge-process.json')):
        pid=2_000_000_000+offset
        c.write(record/name,dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
            pid=pid,start_ticks=1,pgid=pid,sid=pid,ppid=1))
    value=c.native_outcome(record)
    value.update(native_started=True,returncode=1,terminal_observed=False,
        cleanup='observed_group_cleaned',stop_reason='native_failure_event',
        native_failure=native_recovery.classify(dict(type='error',code='native_turn_stalled')),
        execution_processes={name:c.record_ref(record/name)
            for name in ('runner-process.json','native-process.json',
                'watchdog-process.json','bridge-process.json')})
    if situation=='missing':(record/'native-process.json').unlink()
    elif situation in {'watchdog_untracked','bridge_untracked'}:
        name=situation.removesuffix('_untracked')+'-process.json'
        other='bridge-process.json' if name=='watchdog-process.json' else 'watchdog-process.json'
        value['execution_processes'].pop(name)
        value['execution_processes'].pop(other)
        (record/other).unlink()
    elif situation in {'watchdog_changed','bridge_changed'}:
        name=situation.removesuffix('_changed')+'-process.json'
        value['execution_processes'][name]={}
    elif situation in {'watchdog_missing','bridge_missing'}:
        name=situation.removesuffix('_missing')+'-process.json'
        value['execution_processes'][name]=c.record_ref(record/name)
        (record/name).unlink()
    elif situation=='uncleaned':value['cleanup']='cleanup_unknown'
    elif situation=='unknown_started':value['native_started']=None
    elif situation=='unknown_failure':value.update(returncode=None,stop_reason=None)
    elif situation=='unknown_terminal':value['terminal_observed']=None
    elif situation=='boolean_returncode':value.update(returncode=True,stop_reason=None)
    elif situation=='empty_stop':value.update(returncode=None,stop_reason='')
    elif situation=='nonstring_stop':value.update(returncode=None,stop_reason=1)
    elif situation=='duplicate_identity':
        # Rebind the file reference too, so duplicate process identity is the veto.
        c.write(record/'native-process.json',c.read(record/'runner-process.json'))
        value['execution_processes']['native-process.json']=c.record_ref(record/'native-process.json')
    elif situation=='receipt_changed':value['execution_processes']['native-process.json']={}
    elif situation=='unbound':
        receipt=c.read(record/'native-process.json')
        receipt['task_ref']=c.record_ref(root/'jobs/001.json') if attempt else {}
        c.write(record/'native-process.json',receipt)
        value['execution_processes']['native-process.json']=c.record_ref(record/'native-process.json')
    elif situation=='replacement':
        operation_id='a'*32
        c.write(root/'host-control/operations'/f'{operation_id}.json',dict(operation_id=operation_id,
            kind='controller',status='failed',action=dict(kind='worker_resume',step=1,
                expected_attempt=attempt,job_ref=c.record_ref(root/'jobs/001.json'))))
    c.write(record/'native-outcome.json',value)
    (root/'host-run.lock').touch()
    monkeypatch.setattr(instance_control,'request_pause',lambda *_:None)
    monkeypatch.setattr(runtime,'stop_bound_group',lambda *_:pytest.fail('Read-only confirmation signalled a process'))
    observed=[]
    def stopped(receipt,task_ref):
        assert task_ref==binding and receipt['task_ref']==binding
        observed.append(receipt['pid'])
        running={'running':1,'watchdog_running':2,'bridge_running':3}.get(situation)
        return running is None or receipt['pid']!=2_000_000_000+running
    monkeypatch.setattr(runtime,'bound_group_stopped',stopped)
    result=control_operations.confirm_no_held_recovery(root,
        goal_id=c.settings(root)['goal_id'],step=1,expected_attempt=attempt)
    assert result['status']==('held_recovery_stopped' if situation=='clean' else 'cleanup_unknown')
    assert result['cleanup_confirmed'] is (situation=='clean')
    assert result['no_replacement'] is (situation=='clean')
    if situation=='clean':assert sorted(observed)==[2_000_000_000+i for i in range(4)]
