"""Automatic recovery continues in a new context only when the session is the obstacle."""
import json
import sys

import pytest

from scidiscovery.research_loop import (accepted_budget, backends, budget, checkpoint, continuation, contracts as c, controller,
    execution, experiments as e, instance_control, native, native_recovery, profiles, runtime)
from execution_fixtures import execution_registry, remote_registry
from test_automatic_recovery import arbiter_instance, outcome
from test_immediate_interrupt import resume_options, stopped_original
from test_worker_research_admission import batch


def unavailable_session(monkeypatch):
    def unavailable(*args, **kwargs):
        raise continuation.ResumeUnavailable('worker_resume_metadata_unavailable')
    monkeypatch.setattr(continuation, '_automatic_session', unavailable)


def session_lost(tmp_path, monkeypatch, *, code='invalid_api_key', **changes):
    """A bound abnormal exit whose original session cannot be resumed."""
    root, record = arbiter_instance(tmp_path, monkeypatch)
    c.write(record / 'native-intent.json', dict(budget_slice={}))
    value = c.read(record / 'native-outcome.json')
    value.update(outcome(code), execution_processes=value['execution_processes'], thread_id='lost', **changes)
    c.write(record / 'native-outcome.json', value)
    unavailable_session(monkeypatch)
    return root, record


@pytest.mark.parametrize('code,category', [('invalid_api_key', 'permanent'), ('rate_limit_exceeded', 'temporary')])
def test_session_unavailable_selects_counted_new_context(tmp_path, monkeypatch, code, category):
    root, record = session_lost(tmp_path, monkeypatch, code=code)
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'retry' and decision['reason'] == 'native_' + category
    assert decision['new_context'] == 'automatic_session_unavailable'
    assert decision['startup_retry'] is False and decision['delay_seconds'] > 0
    assert decision['counters'] == dict(continues=0, retries=0, wait_seconds=0.)


def test_session_available_keeps_same_session_without_new_context(tmp_path, monkeypatch):
    root, _ = arbiter_instance(tmp_path, monkeypatch)
    c.write(root / 'native-evidence/001/native-intent.json', dict(budget_slice={}))
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'retry' and 'new_context' not in decision


@pytest.mark.parametrize('role',['H','W','A','E'])
def test_hard_quota_stops_without_probing_or_replacing_original_session(tmp_path,monkeypatch,role):
    root,record=session_lost(tmp_path,monkeypatch,code='usage_limit_exceeded')
    c.write(root/'jobs/001.json',dict(role=role,step=1))
    def forbidden(*args,**kwargs):pytest.fail('Hard quota cannot acquire another native context')
    monkeypatch.setattr(continuation,'_automatic_session',forbidden)
    monkeypatch.setattr(continuation,'_automatic_new_context_scope',forbidden)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json')}
    selected=continuation.automatic_decision(root,1)
    assert selected['action']=='stop' and selected['reason']=='provider_quota_exhausted'
    assert selected['counters']==dict(continues=0,retries=0,wait_seconds=0.)
    assert 'new_context' not in selected and not (record/'continuations').exists()
    assert all(path.read_bytes()==raw for path,raw in originals.items())


def test_unknown_failure_and_missing_usage_retain_existing_new_context_progress(tmp_path,monkeypatch):
    root,record=session_lost(tmp_path,monkeypatch,code='unrecognized_native_failure',
        metering=dict(coverage='unknown'),usage=dict(unknown_steps=[1]))
    original=(record/'native-outcome.json').read_bytes()
    selected=continuation.automatic_decision(root,1)
    assert selected['action']=='retry' and selected['reason']=='native_unknown'
    assert selected['new_context']=='automatic_session_unavailable'
    assert (record/'native-outcome.json').read_bytes()==original


def test_explicit_exact_attempt_can_resume_after_quota_without_refunding_consumption(tmp_path,monkeypatch):
    root,record,target=stopped_original(tmp_path,monkeypatch)
    value=c.read(record/'native-outcome.json')
    value.update(native_started=True,terminal_observed=False,stop_reason='native_failure_event',
        cleanup='observed_group_cleaned',native_failure=native_recovery.classify(
            dict(type='turn.failed',code='usage_limit_exceeded')))
    c.write(record/'native-outcome.json',value)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json')}
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    intent=continuation._reenter_locked(root,1,explicit=True,expected_attempt=0,
        native_intent_ref=target['native_intent_ref'],new_context=True)
    saved=c.read(record/'interruption.json')
    assert launched==[(root,1,1)] and intent['explicit_recovery'] is True
    assert intent.get('automatic_recovery') is None
    assert intent['budget_slice']['previous_tokens']==saved['budget_slice']['observed_tokens']
    assert intent['budget_slice']['previous_seconds']==saved['budget_slice']['advance_seconds']
    assert all(path.read_bytes()==raw for path,raw in originals.items())


def queued_legacy_recovery(tmp_path,monkeypatch,*,code='usage_limit_exceeded',same_session=False):
    """Author a historical accepted slot before the current launch admission."""
    if same_session:
        # This mechanical peer explicitly declares its historical recovery
        # capability; ordinary Protocol does not support automatic recovery.
        capability=backends.Protocol.recovery_capability
        monkeypatch.setattr(backends.Protocol,'recovery_capability',lambda self,kind:
            dict(status='supported',mechanism='synthetic_recovery_peer')
                if kind in {'automatic_recovery','resume'} else capability(self,kind))
        monkeypatch.setattr(backends.Protocol,'supports_resume',property(lambda self:True))
    root,source,target=stopped_original(tmp_path,monkeypatch)
    budget.amend(root,max_steps=6,authorization_note='Mechanical quota recovery fixture.',
        authorization_statement='Reserve six total mechanical fixture steps.')
    value=c.read(source/'native-outcome.json')
    value.pop('terminal_evidence',None)  # Historical compact writer receipt.
    value.update(native_started=True,returncode=1,terminal_observed=False,
        stop_reason='native_failure_event',cleanup='observed_group_cleaned',
        native_failure=native_recovery.classify(dict(type='turn.failed',code=code)))
    if same_session:
        from scidiscovery.research_loop.native_usage import stream_binding
        (source/'native.jsonl').write_text(json.dumps(dict(type='turn.failed',code=code))+'\n')
        value.update(native_stream=stream_binding(source/'native.jsonl'),native_activity_observed=True)
    c.write(source/'native-outcome.json',value)
    retained_session=dict(thread_id='retained-original-thread',home=str(root/'native-homes/001'),
        path=str(root/'native-homes/001/session.jsonl'))
    accept=accepted_budget.accept_native
    def author_old_slot(instance,step,record,intent):
        if same_session and intent.get('attempt')==1:
            intent=dict(intent,continuation_kind='automatic_recovery',context_mode='same_session',
                session=retained_session)
            for key in ('explicit_recovery','recovery_new_context','context_reason','interruption',
                    'native_home','native_home_mode','science_resume'):
                intent.pop(key,None)
        return accept(instance,step,record,intent)
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    with monkeypatch.context() as old_writer:
        old_writer.setattr(accepted_budget,'accept_native',author_old_slot)
        continuation._reenter_locked(root,1,explicit=True,expected_attempt=0,
            native_intent_ref=target['native_intent_ref'],new_context=True,
            automatic=dict(action='retry',reason='native_permanent' if code=='usage_limit_exceeded' else 'native_unknown',
                source_attempt=0,counters=dict(continues=0,retries=0,wait_seconds=0.),
                startup_retry=False,wait_seconds=0.),context_reason='automatic_session_unavailable')
    queued=source/'continuations/001'
    assert runtime.node_state(root,1)=='unstarted'
    assert accepted_budget.native_attempt(root,1,queued)['intent']==c.read(queued/'native-intent.json')
    return root,source,queued


def cold_owner(root,monkeypatch,*,fake_preparation=False):
    """Exercise real wait/start/run owner calls with stopped synthetic receipts."""
    calls=[]
    def start(instance,step,attempt=0):
        calls.append(attempt)
        record=execution.record(instance,step,attempt)
        binding=execution.identity(instance,step,attempt)
        for offset,name in enumerate(('runner-process.json','watchdog-process.json')):
            pid=2_000_000_000+attempt*10+offset
            c.write(record/name,dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
                pid=pid,start_ticks=1,pgid=pid,sid=pid,ppid=1))
        return native.run_native(instance,step,attempt)
    monkeypatch.setattr(runtime,'start',start)
    if fake_preparation:
        def prepare(*args,**kwargs):
            raise RuntimeError('Fake provider preparation reached after admission')
        monkeypatch.setattr(native,'_shared_view_context',prepare)
    return calls


@pytest.mark.parametrize('same_session',[False,True])
def test_queued_quota_cold_owner_stops_then_explicit_resume_uses_new_attempt(
        tmp_path,monkeypatch,same_session):
    root,source,queued=queued_legacy_recovery(tmp_path,monkeypatch,same_session=same_session)
    originals={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json',
        queued/'native-intent.json')}
    # A quota refusal needs no mutable provider session. This guard must never
    # inspect an unavailable old session before publishing the known refusal.
    def unavailable(*args,**kwargs):pytest.fail('Quota launch touched an unavailable provider session')
    monkeypatch.setattr(backends.Protocol,'validate_resume_session',unavailable)
    calls=cold_owner(root,monkeypatch,fake_preparation=True)
    try:
        native.wait_native(root,1)
    except continuation.ResumeUnavailable as error:
        if str(error)!='provider_quota_exhausted':raise
    else:pytest.fail('Queued hard quota did not stop the original native owner')
    refused=c.native_outcome(queued);intent=c.read(queued/'native-intent.json')
    assert native_recovery.quota_launch_refused(refused,intent=intent)
    assert refused['native_started'] is False and refused['cleanup'] is None
    assert refused['native_failure'] is None and refused['stop_reason']=='provider_quota_exhausted'
    assert refused['thread_id']==('retained-original-thread' if same_session else None)
    assert refused['provider_quota_source']['outcome_ref']==c.record_ref(source/'native-outcome.json')
    assert not (queued/'native-process.json').exists() and runtime.node_state(root,1)=='terminal'
    # The launch-only guard above proves that known quota refuses before any
    # provider session preparation. Status now owns a separate capability
    # check: an unavailable inherited session selects explicit new context.
    def invalid_session(*args,**kwargs):raise ValueError('Mechanical retained session is unavailable')
    monkeypatch.setattr(backends.Protocol,'validate_resume_session',invalid_session)
    stopped=continuation.technical_stop(root,c.read(root/'jobs/001.json'),queued,refused)
    assert stopped['reason']=='provider_quota_exhausted' and stopped['expected_attempt']==1
    assert stopped['native_intent_ref']==c.record_ref(queued/'native-intent.json')
    assert stopped['after_interrupt'] is True and stopped['new_context'] is True
    assert stopped['supported_actions']==['worker-resume']
    quota_bytes=(queued/'native-outcome.json').read_bytes();before=native.usage(root)
    with pytest.raises(RuntimeError,match='Fake provider preparation reached after admission'):
        continuation.start(root,1,after_interrupt=True,expected_attempt=1,new_context=True,
            native_intent_ref=c.record_ref(queued/'native-intent.json'))
    successor=source/'continuations/002';resumed=c.read(successor/'native-intent.json')
    assert calls==[1,2] and resumed['continuation_kind']=='operator_resume'
    assert resumed.get('automatic_recovery') is None and resumed['context_mode']=='new_context'
    assert resumed['operator_resume']['source_attempt']==1
    assert resumed['budget_slice']['previous_tokens']>=intent['budget_slice']['previous_tokens']
    assert resumed['budget_slice']['previous_seconds']>=intent['budget_slice']['previous_seconds']
    assert native.usage(root)['unknown_steps']==before['unknown_steps']==[1]
    assert (queued/'native-outcome.json').read_bytes()==quota_bytes
    assert all(path.read_bytes()==raw for path,raw in originals.items())


def test_queued_unknown_cold_owner_keeps_existing_new_context_admission(tmp_path,monkeypatch):
    root,source,queued=queued_legacy_recovery(tmp_path,monkeypatch,code='unrecognized_native_failure')
    originals={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json',
        queued/'native-intent.json')}
    calls=cold_owner(root,monkeypatch,fake_preparation=True)
    with pytest.raises(RuntimeError,match='Fake provider preparation reached after admission'):
        native.wait_native(root,1)
    assert calls==[1] and c.read(queued/'native-outcome.json')['stop_reason']!='provider_quota_exhausted'
    assert all(path.read_bytes()==raw for path,raw in originals.items())


@pytest.mark.parametrize('changed',['missing_source_ref','foreign_source_ref','missing_watchdog'])
def test_quota_refusal_resume_requires_exact_source_and_stopped_owner_receipts(tmp_path,monkeypatch,changed):
    root,source,queued=queued_legacy_recovery(tmp_path,monkeypatch)
    cold_owner(root,monkeypatch)
    with pytest.raises(continuation.ResumeUnavailable,match='provider_quota_exhausted'):
        native.wait_native(root,1)
    outcome=c.read(queued/'native-outcome.json')
    if changed=='missing_watchdog':(queued/'watchdog-process.json').unlink()
    else:
        outcome['provider_quota_source']['outcome_ref']=({} if changed=='missing_source_ref'
            else dict(path='/foreign/native-outcome.json'))
        c.write(queued/'native-outcome.json',outcome)
    frozen=(queued/'native-outcome.json').read_bytes()
    monkeypatch.setattr(runtime,'start',lambda *args:pytest.fail('Unqualified quota refusal launched a successor'))
    with pytest.raises(continuation.ResumeUnavailable,match='process_receipt_missing|original_not_cleanly_interrupted'):
        continuation.start(root,1,after_interrupt=True,expected_attempt=1,new_context=True,
            native_intent_ref=c.record_ref(queued/'native-intent.json'))
    assert not (source/'continuations/002').exists()
    assert (queued/'native-outcome.json').read_bytes()==frozen


@pytest.mark.parametrize('blocked,action,reason', [
    ('cleanup', 'stop', 'automatic_recovery_cleanup_unknown'),
    ('running', 'none', 'worker_resume_original_running'),
    ('pause', 'stop', 'worker_resume_paused_or_closeout'),
    ('attempt_limit', 'stop', 'automatic_recovery_attempt_limit'),
    ('call_unknown', 'stop', 'automatic_recovery_original_call_unknown'),
    ('formal_review', 'stop', 'automatic_recovery_permanent_failure'),
    ('work_repair', 'stop', 'automatic_recovery_special_scope_unavailable'),
])
def test_other_obstacles_still_refuse_new_context(tmp_path, monkeypatch, blocked, action, reason):
    root, record = session_lost(tmp_path, monkeypatch)
    if blocked == 'cleanup':
        value = c.read(record / 'native-outcome.json');value['cleanup'] = 'cleanup_unknown'
        c.write(record / 'native-outcome.json', value)
    elif blocked == 'running':
        monkeypatch.setattr(runtime, 'process_matches', lambda *_:True)
    elif blocked == 'pause':
        c.write(root / 'pause.request', dict(reason='user pause'))
    elif blocked == 'attempt_limit':
        from scidiscovery.research_loop import configuration_updates
        monkeypatch.setattr(configuration_updates, 'for_step', lambda *_:dict(resume_policy=dict(
            automatic_recovery=native_recovery.policy(dict(max_attempts=0)))))
    elif blocked == 'call_unknown':
        from scidiscovery.research_loop import native_usage
        value = c.read(record / 'native-outcome.json');value['technical_diagnostic'] = 'fixture'
        c.write(record / 'native-outcome.json', value)
        monkeypatch.setattr(native_usage, 'transport_diagnostic',
            lambda item:dict(original_call_state='unknown') if item == 'fixture' else None)
    elif blocked == 'formal_review':
        c.write(root / 'jobs/001.json', dict(role='W', step=1, formal_review=dict(subject='fixture')))
    else:
        c.write(record / 'native-intent.json', dict(budget_slice={}, work_repair=dict(code='fixture')))
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == action and decision['reason'] == reason
    assert 'new_context' not in decision


def test_pure_decision_counts_new_context_against_existing_limits():
    limits = native_recovery.policy(dict(max_attempts=2))
    failure = outcome('invalid_api_key')
    used = dict(continues=0, retries=1, wait_seconds=5.)
    chosen = native_recovery.decision(failure, limits, used, session_available=False, new_context_available=True)
    assert chosen['action'] == 'retry' and chosen['new_context'] == 'automatic_session_unavailable'
    exhausted = native_recovery.decision(failure, limits, dict(used, retries=2), session_available=False,
        new_context_available=True)
    assert exhausted['action'] == 'stop' and exhausted['reason'] == 'automatic_recovery_attempt_limit'
    refused = native_recovery.decision(failure, limits, used, session_available=False)
    assert refused['reason'] == 'automatic_recovery_permanent_failure' and 'new_context' not in refused
    counted = native_recovery.counters([{}, dict(continuation_kind='reentry', context_mode='new_context',
        context_reason='automatic_session_unavailable', automatic_recovery=dict(action='retry', wait_seconds=5.))])
    assert counted == dict(continues=0, retries=1, wait_seconds=5.)


def test_automatic_start_hands_new_context_to_explicit_reentry_owner(tmp_path, monkeypatch):
    root, record = session_lost(tmp_path, monkeypatch)
    decision = continuation.automatic_decision(root, 1)
    from scidiscovery.research_loop import fork_runtime, handoff_state
    monkeypatch.setattr(continuation, 'validate_launcher', lambda *_:pytest.fail('session launcher is not required'))
    monkeypatch.setattr(continuation, 'validate_task', lambda root, step, **_:c.read(root / 'jobs/001.json'))
    monkeypatch.setattr(handoff_state, 'material_inputs', lambda root, job, **_:job)
    monkeypatch.setattr(fork_runtime, 'local_steps', lambda *_args, **_kwargs:[])
    monkeypatch.setattr(budget, 'accept_continuation', lambda *_args, **_kwargs:pytest.fail('same-session admission'))
    seen = []
    monkeypatch.setattr(continuation, '_reenter_locked', lambda root, step, **kwargs:seen.append((step, kwargs)) or 'started')
    state = record / 'automatic-recovery.json'
    c.write(state, dict(local_wait_seconds=decision['delay_seconds'], status='ready'))
    wait = dict(waited_seconds=decision['delay_seconds'], record_ref=c.record_ref(state))
    assert continuation._automatic_start_locked(root, 1, decision, recovery_wait=wait) == 'started'
    (step, kwargs), = seen
    assert step == 1 and kwargs['explicit'] is True and kwargs['new_context'] is True
    assert kwargs['expected_attempt'] == 0
    assert kwargs['native_intent_ref'] == dict(path=str(record / 'native-intent.json'))
    assert kwargs['context_reason'] == 'automatic_session_unavailable'
    assert kwargs['job'] == c.read(root / 'jobs/001.json')
    assert kwargs['inventory'] is None
    assert kwargs['automatic'] == dict(action='retry', reason='native_permanent', source_attempt=0,
        counters=decision['counters'], startup_retry=False, wait_seconds=decision['delay_seconds'],
        wait_record=c.record_ref(state))


def test_explicit_reentry_owner_records_automatic_new_context(tmp_path, monkeypatch):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    value = c.read(record / 'native-outcome.json')
    value.update(stop_reason='native_failure_event', cleanup='observed_group_cleaned')
    c.write(record / 'native-outcome.json', value)
    launched = []
    monkeypatch.setattr(runtime, 'start', lambda *args:launched.append(args))
    request = dict(action='retry', reason='native_permanent', source_attempt=0,
        counters=dict(continues=0, retries=0, wait_seconds=0.), startup_retry=False, wait_seconds=0.)
    saved_brief = authored_checkpoint(record)
    intent = continuation._reenter_locked(root, 1, explicit=True, expected_attempt=0,
        native_intent_ref=target['native_intent_ref'], new_context=True, automatic=request,
        context_reason='automatic_session_unavailable')
    saved = c.read(record / 'continuations/001/native-intent.json')
    assert saved == intent and launched == [(root, 1, 1)]
    assert intent['continuation_kind'] == 'reentry' and intent['context_mode'] == 'new_context'
    assert intent['context_reason'] == 'automatic_session_unavailable' and 'session' not in intent
    assert intent['explicit_recovery'] is True and intent['recovery_new_context'] is True
    assert intent['native_home'] == str(root / 'native-homes/001/context-001')
    assert 'native_home_mode' not in intent and intent['automatic_recovery'] == request
    assert native_recovery.counters([c.read(record / 'native-intent.json'), intent])['retries'] == 1
    # An automatic replacement never clears the operator's pause request.
    assert (root / 'pause.request').exists()
    assert intent['science_resume'] == saved_brief
    assert launched_brief(root, record, monkeypatch) == (saved_brief, True)


def test_recovery_stop_reports_its_own_status_not_output_repair():
    assert controller._recovery_status(continuation.ResumeUnavailable('worker_resume_metadata_unavailable')) == 'recovery_unavailable'
    stopped = controller._AutomaticRecoveryUnavailable('automatic_recovery_cleanup_unknown')
    assert controller._recovery_status(stopped) == 'automatic_recovery_stopped'
    repair = continuation.ResumeUnavailable('worker_resume_unsupported')
    repair.status = 'output_repair_unavailable'
    assert controller._recovery_status(repair) == 'output_repair_unavailable'


BRIEF = dict(version=1, task='science-task.json', science_status='present',
    scientific_summary='Stopped W: sweep B reduced loss; sweep C pending.',
    current_understanding='Mechanism B dominates at small width.',
    research_memory=dict(candidates=[dict(id='candidate-b', summary='width 3 variant')]))


def authored_checkpoint(record):
    c.write(record / 'checkpoint.json', dict(version=1, resume_brief=BRIEF))
    return BRIEF


def launched_brief(root, record, monkeypatch):
    """Launch the accepted successor up to submission; return brief and prompt pointer."""
    stale = c.workspace(root, 1) / 'work/science-resume.json'
    stale.parent.mkdir(parents=True, exist_ok=True)
    c.write(stale, dict(version=1, scientific_summary='older fragment brief'))
    successor = record / 'continuations/001'
    instance_control.request_interrupt(root, step=1, expected_attempt=1,
        native_intent_ref=dict(path=str(successor / 'native-intent.json')))
    prompts = []
    render = native.render_scientific_request
    monkeypatch.setattr(native, 'render_scientific_request',
        lambda *args, **kwargs:prompts.append(render(*args, **kwargs)) or prompts[-1])
    with pytest.raises(RuntimeError, match='before native submission'):
        native.run_native(root, 1, 1)
    return c.read(stale), native.NEW_CONTEXT_INSTRUCTION in prompts[-1][0]


def test_operator_new_context_receives_stopped_attempt_brief(tmp_path, monkeypatch):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    saved_brief = authored_checkpoint(record)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target, new_context=True))
    intent = c.read(record / 'continuations/001/native-intent.json')
    assert intent['context_mode'] == 'new_context' and intent['science_resume'] == saved_brief
    assert launched_brief(root, record, monkeypatch) == (saved_brief, True)


def test_missing_checkpoint_freezes_explicit_unavailable_brief(tmp_path, monkeypatch):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target, new_context=True))
    intent = c.read(record / 'continuations/001/native-intent.json')
    assert intent['science_resume']['diagnostic'] == 'resume_brief_unavailable'
    written, pointed = launched_brief(root, record, monkeypatch)
    assert written == intent['science_resume'] and pointed


def test_same_session_operator_resume_has_no_new_context_brief(tmp_path, monkeypatch):
    from scidiscovery.research_loop import backends
    root, record, target = stopped_original(tmp_path, monkeypatch)
    authored_checkpoint(record)
    select = c.settings_for_job
    monkeypatch.setattr(c, 'settings_for_job', lambda *args, **kwargs:dict(select(*args, **kwargs),
        resume_policy=dict(max_attempts=2)))
    monkeypatch.setattr(backends.Protocol, 'supports_resume', property(lambda self:True))
    monkeypatch.setattr(continuation, '_automatic_session', lambda *_:dict(thread_id='original', home='original'))
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target))
    intent = c.read(record / 'continuations/001/native-intent.json')
    assert intent['context_mode'] == 'same_session' and 'science_resume' not in intent


def test_changed_new_context_brief_is_rejected():
    continuation._validate_new_context_brief(dict(context_mode='new_context', science_resume=BRIEF),
        dict(resume_brief=BRIEF))
    with pytest.raises(ValueError, match='resume brief'):
        continuation._validate_new_context_brief(dict(context_mode='new_context', science_resume=BRIEF), None)
    with pytest.raises(ValueError, match='resume brief'):
        continuation._validate_new_context_brief(dict(context_mode='same_session', science_resume=BRIEF),
            dict(resume_brief=BRIEF))


@pytest.mark.parametrize('checkpoint_present', [False, True])
def test_full_record_audit_consumes_exact_stopped_checkpoint(tmp_path, monkeypatch, checkpoint_present):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    value = c.read(record / 'native-outcome.json')
    value.update(stop_reason='native_failure_event', cleanup='observed_group_cleaned')
    c.write(record / 'native-outcome.json', value)
    if checkpoint_present:authored_checkpoint(record)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    continuation._reenter_locked(root, 1, explicit=True, expected_attempt=0,
        native_intent_ref=target['native_intent_ref'], new_context=True)
    expected=[record, record / 'continuations/001']
    assert execution.validate_records(root, 1) == expected
    if checkpoint_present:
        c.write(record / 'checkpoint.json', dict(version=1, resume_brief=dict(BRIEF,
            scientific_summary='Changed stopped original')))
        with pytest.raises(ValueError, match='resume brief'):
            execution.validate_records(root, 1)


def test_operator_resume_validator_consumes_owner_facts_without_reads(tmp_path, monkeypatch):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    authored_checkpoint(record)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target, new_context=True))
    intent=c.read(record / 'continuations/001/native-intent.json')
    facts=dict(source=c.read(record / 'native-intent.json'),
        outcome=c.read(record / 'native-outcome.json'), interrupt=c.read(record / 'interrupt.request'),
        saved_checkpoint=c.read(record / 'checkpoint.json'))
    monkeypatch.setattr(c, 'read', lambda *args:pytest.fail('Pure validator reopened an original'))
    monkeypatch.setattr(continuation, 'stopped_checkpoint',
        lambda *args:pytest.fail('Pure validator reloaded its checkpoint'))
    continuation.validate_operator_resume(root, 1, intent, record, **facts)
    with pytest.raises(ValueError, match='resume brief'):
        continuation.validate_operator_resume(root, 1, intent, record, **dict(facts, saved_checkpoint=None))


@pytest.mark.parametrize('kind', ['reentry', 'operator_resume'])
def test_legacy_new_context_brief_consumer_and_operator_startup(
        tmp_path, monkeypatch, kind):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    authored_checkpoint(record)
    if kind=='reentry':
        # Pure consumer contract: its owner has already verified this accepted
        # legacy value. This fixture's real stop happened before submission,
        # so it cannot establish submitted-process cleanup for a reentry owner.
        job=c.read(root/'jobs/001.json');source=c.read(record/'native-intent.json')
        settings=c.settings(root)
        anchor=dict(source['budget_slice'],previous_tokens=0,previous_seconds=0.)
        saved=dict(advance_seconds=anchor['advance_seconds'],
            budget_slice=dict(observed_tokens=0,advance_seconds=0.))
        legacy=dict(attempt=1,continuation_kind='reentry',context_mode='new_context',
            explicit_recovery=True,native_home=str(root/'native-homes/001/context-001'),
            interruption=dict(path=str(record/'interruption.json')),budget_slice=anchor)
        facts=dict(saved=saved,original=source,settings=settings,source_session=None,
            accepted_anchor=anchor,saved_checkpoint=dict(version=1,resume_brief=BRIEF))
        continuation.validate_reentry(root,job,legacy,record,**facts,accepted_intent=dict(legacy))
        with pytest.raises(ValueError,match='resume brief'):
            continuation.validate_reentry(root,job,legacy,record,**facts)
        work=c.workspace(root,1)
        c.write(work/'work/science-resume.json',dict(version=1,scientific_summary='stale previous brief'))
        native.write_science_resume(work,intent=legacy)
        assert c.read(work/'work/science-resume.json')['diagnostic']=='science_resume_view_unavailable'
        return
    accept=accepted_budget.accept_native
    def accept_legacy(instance,step,path,intent):
        # Retain a historical ledger original, before science_resume existed.
        legacy=dict(intent);legacy.pop('science_resume')
        return accept(instance,step,path,legacy)
    monkeypatch.setattr(accepted_budget, 'accept_native', accept_legacy)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target, new_context=True))
    successor=record/'continuations/001'
    original=(successor/'native-intent.json').read_bytes()
    assert 'science_resume' not in c.read(successor/'native-intent.json')
    assert execution.validate_records(root, 1)==[record,successor]
    written,pointed=launched_brief(root,record,monkeypatch)
    assert written['diagnostic']=='science_resume_view_unavailable' and pointed
    assert (successor/'native-intent.json').read_bytes()==original


def test_deleted_brief_cannot_claim_accepted_legacy_absence(tmp_path, monkeypatch):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    authored_checkpoint(record)
    monkeypatch.setattr(runtime, 'start', lambda *args:None)
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs:{})
    continuation.start(root, 1, **resume_options(target, new_context=True))
    path=record/'continuations/001/native-intent.json'
    changed=c.read(path);changed.pop('science_resume');c.write(path,changed)
    with pytest.raises(ValueError, match='resume brief'):
        execution.validate_records(root, 1)


def test_pi_new_context_rotates_private_session_store_without_changing_auth_home(tmp_path):
    from scidiscovery.research_loop.pi_backend import Pi
    from scidiscovery.research_loop.pi_sessions import session_path
    root=tmp_path/'instance';work=tmp_path/'work';work.mkdir()
    old=root/'native-homes/001';old.mkdir(parents=True)
    original=session_path(old,work);original.parent.mkdir()
    original.write_bytes(b'exact retained Pi session bytes\n');before=original.read_bytes()
    profile=dict(model='fixture/model',reasoning_effort='high',service_tier=None)
    settings=dict(native_launcher_argv=[str(tmp_path/'pi')],**profile,
        native_options=dict(workspace='workspace-write',network=True,web='disabled',subagents=False),
        resume_policy=Pi.resume_policy_defaults())
    backend=Pi(settings)  # The provider validates the frozen policy declaration.
    with pytest.raises(ValueError,match='cannot redirect inherited authentication'):
        Pi(dict(settings,resume_policy=dict(settings['resume_policy'],native_home=str(old))))
    anchor=dict(boot_id='fixture-boot',advance_seconds=0.,previous_tokens=0,previous_seconds=0.,shared_limits={})
    source=dict(native_home=str(old),budget_slice=anchor)
    saved=dict(advance_seconds=0.,budget_slice=dict(observed_tokens=0,advance_seconds=0.))
    fresh=old/'context-001'
    intent=dict(attempt=1,context_mode='new_context',explicit_recovery=True,recovery_new_context=True,
        interruption=dict(path=str(old/'interruption.json')),budget_slice=anchor,
        native_home=str(fresh),context_reason='automatic_session_unavailable',automatic_recovery={},
        science_resume=continuation.new_context_brief(None))
    facts=dict(saved=saved,original=source,settings=settings,source_session=None,
        accepted_anchor=anchor,saved_checkpoint=None)
    with pytest.raises(ValueError,match='explicit original scope'):
        continuation.validate_reentry(root,dict(step=1),dict(intent,native_home_mode='retained',
            native_home=str(old)),old,**facts)
    continuation.validate_reentry(root,dict(step=1),intent,old,**facts)
    with pytest.raises(ValueError,match='fresh exact private session'):
        backend.bind_attempt(old,work)
    fresh.mkdir()
    backend.bind_attempt(fresh,work)
    args=backend.launch(profile,work,work/'pending.json',work/'schema.json','fixture instruction')
    assert args[args.index('--session')+1]==str(session_path(fresh,work))
    assert '--resume-proof' not in args and session_path(fresh,work)!=original
    environment=dict(HOME=str(tmp_path/'user-home'),PI_CODING_AGENT_DIR=str(tmp_path/'agent-auth'))
    expected=dict(environment);backend.apply_home(environment,fresh,isolated=True)
    assert environment==expected and original.read_bytes()==before


# A standard single-executable Codex entry. It implements only the local wire:
# the first real turn fails without a resumable metadata binding; the second
# real turn must start a fresh thread using the same original sentinel home.
NEW_THREAD_CODEX = r'''import json,os,pathlib,shlex,subprocess,sys,tomllib
args=sys.argv[1:];work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE'])
home=pathlib.Path(os.environ['CODEX_HOME'])
assert (home/'sentinel').read_text()=='original-home-no-credentials'
assert pathlib.Path(os.environ['THIN_HWA_NATIVE_HOME'])==home
config={}
def merge(target,source):
 for key,value in source.items():
  if isinstance(value,dict) and isinstance(target.get(key),dict):merge(target[key],value)
  else:target[key]=value
for index,arg in enumerate(args[:-1]):
 if arg=='-c':merge(config,tomllib.loads(args[index+1]))
def send(value):print(json.dumps(value,separators=(',',':')),flush=True)
def receive():return json.loads(sys.stdin.readline())
request=receive();assert request['method']=='initialize';send(dict(id=request['id'],result={}))
assert receive()['method']=='initialized';request=receive()
if request['method']=='hooks/list':
 hooks=[]
 for name,key,event in [('PostToolUse','post_tool_use','postToolUse'),('PostModelRequest','post_model_request','postModelRequest'),('PostCompact','post_compact','postCompact')]:
  if name not in config.get('hooks',{}):continue
  handler=config['hooks'][name][0]['hooks'][0]
  hooks.append(dict(key='/<session-flags>/config.toml:'+key+':0:0',eventName=event,
   enabled=True,isManaged=False,trustStatus='untrusted',currentHash='sha256:'+'0'*64,
   source='sessionFlags',sourcePath='/<session-flags>/config.toml',handlerType='command',
   command=handler['command'],timeoutSec=handler['timeout'],additionalContextLimit=handler.get('additionalContextLimit')))
 send(dict(id=request['id'],result=dict(data=[dict(cwd=str(work),hooks=hooks,warnings=[],errors=[])])))
 raise SystemExit(0)
assert request['method']=='thread/start',request
start=request['params'];assert start['cwd']==str(work) and start['approvalPolicy']=='never'
assert start['model']=='fixture-no-model' and start['sandbox']=='workspace-write'
assert config['model_reasoning_effort']=='high' and config['features']['multi_agent'] is False
assert config['sandbox_workspace_write']['network_access'] is False and config['web_search']=='disabled'
log=work/'work/native-launches.jsonl';number=len(log.read_text().splitlines())+1 if log.exists() else 1
assert number<=2,'Unexpected replay'
thread='11111111-2222-4333-8444-'+f'{number:012d}'
with log.open('a') as stream:stream.write(json.dumps(dict(home=str(home),user_home=os.environ['HOME'],argv=args,start=request,thread=thread))+'\n')
send(dict(id=request['id'],result=dict(thread=dict(id=thread,turns=[]),model=start['model'],cwd=str(work),
 approvalPolicy='never',sandbox=dict(type='workspaceWrite',writableRoots=[],networkAccess=False),
 reasoningEffort=config['model_reasoning_effort'],serviceTier=start.get('serviceTier'))))
request=receive();assert request['method']=='turn/start';turn=request['params']
assert turn['threadId']==thread and turn['model']==start['model'] and turn['approvalPolicy']=='never'
assert turn.get('effort')=='high'
prompt=turn['input'][0]['text'];turn_id='turn-'+str(number)
send(dict(id=request['id'],result=dict(turn=dict(id=turn_id,items=[],status='inProgress'))))
if number==1:
 (work/'work/original-work').write_text('exact original partial work')
 send(dict(method='turn/completed',params=dict(threadId=thread,turn=dict(id=turn_id,status='failed'))))
 raise SystemExit(0)
assert (work/'work/original-work').read_text()=='exact original partial work'
assert "Read work/science-resume.json first: the stopped attempt's frozen brief." in prompt
assert 'never replay an accepted or unknown experiment' in prompt
brief=json.loads((work/'work/science-resume.json').read_text())
assert brief['science_status']=='missing' and brief.get('scientific_summary')!='stale previous brief'
(work/'work/consumed-brief.json').write_text(json.dumps(brief))
session=home/'sessions/fresh-thread.jsonl';session.parent.mkdir(parents=True,exist_ok=True)
session.write_bytes(b'opaque native original\n')
handler=config['hooks']['PostModelRequest'][0]['hooks'][0]
event=dict(session_id=thread,cwd=str(work),transcript_path=str(session),hook_event_name='PostModelRequest',
 status='completed',token_usage=dict(input_tokens=11,cached_input_tokens=2,output_tokens=3))
reported=subprocess.run(shlex.split(handler['command']),input=json.dumps(event),text=True,capture_output=True,timeout=handler['timeout'])
assert reported.returncode==0,reported.stderr
payload=dict(summary='Original W continued in a fresh thread',scientific_result='Mechanical continuity only.',
 limitations=['The original experiment remains unknown; no scientific qualification.'],implementation_selection=None,
 mechanism_findings=None,stage_intent='review',
 consultation_question='Does this mechanical continuation preserve the original uncertainty without scientific qualification?')
task=json.loads((work/'science-task.json').read_text())
nominations=task.get('candidate_nomination_mechanisms',[])
if nominations:
 payload['candidate_nominations']=dict(representatives=[],extras=[],gaps=[dict(mechanism_ref=row['mechanism_ref'],
  reason='No scientifically suitable candidate is established by this transport fixture.') for row in nominations if row['status']!='waived'])
send(dict(method='item/completed',params=dict(threadId=thread,turnId=turn_id,
 item=dict(type='agentMessage',text=json.dumps(payload),phase='final_answer'))))
send(dict(method='turn/completed',params=dict(threadId=thread,turn=dict(id=turn_id,status='completed'))))
'''


@pytest.mark.process_e2e
def test_controller_new_thread_retains_frozen_codex_home_and_unknown_original(tmp_path, monkeypatch, remote_registry):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Mechanical continuation only; no scientific qualification.')
    home=tmp_path/'original-native-home';home.mkdir()
    user_home=tmp_path/'user-home';user_home.mkdir();monkeypatch.setenv('HOME',str(user_home))
    sentinel=home/'sentinel';sentinel.write_text('original-home-no-credentials')
    monkeypatch.setenv('CODEX_HOME',str(home))
    launcher=tmp_path/'codex';launcher.write_text('#!'+sys.executable+'\n'+NEW_THREAD_CODEX);launcher.chmod(0o700)
    options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False)
    defaults=backends.selected(dict(native_launcher_argv=[str(launcher)],native_options=options)).default_resume_policy()
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,defaults['launcher'],max_tokens=10000,max_seconds=120,max_steps=6,
        model='fixture-no-model',reasoning_effort='high',search_policy=None,experiment_mode='external',
        native_options=options,resume_policy=defaults['policy'],
        node_budget_policy={role:dict(max_observed_tokens=1000,max_seconds=30) for role in 'HWAE'})
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','fresh thread fixture')
    job=c.build_job(root,1,'W',[]);record=execution.origin(root,1);work=c.workspace(root,1)
    settings=c.settings(root,job)
    limits=continuation.validate_launcher(root,1)
    assert limits['output_only'] is True and limits['native_home']==str(home)
    anchor=budget.accept_node(root,job)
    accepted_budget.accept_native(root,1,record,dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,**profiles.binding(settings,job),budget_slice=anchor))
    config=e.configure(root,1,'remote_execution:fixture',dict(max_seconds=2,outcome='unknown'),work/'work/execution.json')
    source=work/'code/original-experiment.json';source.parent.mkdir(exist_ok=True)
    source.write_text('{"message":"remote-original"}\n')
    submitted=e.dispatch_descriptor(config,e.LocalFileDescriptor(name='input',local_path=str(source),
        size_bytes=source.stat().st_size,media_type='application/json'),
        mechanism=batch(question='Can this exact unknown original be reconciled without replay?'))
    assert submitted['status']=='unknown'
    call=submitted['call_id'];records=e.Records(config)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',
        records.directory(call)/'accepted.json',records.directory(call)/'submission.json')}
    c.write(work/'work/science-resume.json',dict(version=1,scientific_summary='stale previous brief'))
    before=budget.used_steps(root)
    def original_accepted_turn(instance,step):
        runtime.start(instance,step)
        try:return native.wait_native(instance,step)
        except continuation.AutomaticRecoveryRequired as error:
            # Capture after the real stopped writer, through the existing
            # checkpoint publisher; this fixture adds no scientific output.
            checkpoint._capture(instance,job,record,inventory=error.inventory)
            raise
    with controller._writer(root):
        result=controller._native_call(root,1,operation=original_accepted_turn)
    successor=record/'continuations/001'
    intent=c.read(successor/'native-intent.json');first=c.read(record/'native-outcome.json')
    final=c.read(successor/'native-outcome.json')
    brief=c.read(record/'checkpoint.json')['resume_brief']
    assert result['role']=='W' and result['stage_intent']=='review'
    assert first['native_started'] is True and first['terminal_observed'] is False
    assert first['cleanup']=='observed_group_cleaned' and first['native_identity']['session'] is None
    assert intent['context_mode']=='new_context' and 'session' not in intent
    assert intent['native_home_mode']=='retained' and intent['native_home']==str(home)
    assert intent['native_profile']==c.read(record/'native-intent.json')['native_profile']
    assert intent['science_resume']==brief==c.read(work/'work/consumed-brief.json')
    assert final['returncode']==0 and final['terminal_observed'] is True and final['stop_reason'] is None
    assert final['cleanup']=='observed_group_cleaned' and final['native_permissions']==first['native_permissions']
    assert final['native_identity']['home']==str(home) and first['native_identity']['home']==str(home)
    launches=[json.loads(line) for line in (work/'work/native-launches.jsonl').read_text().splitlines()]
    assert len(launches)==2 and len({row['thread'] for row in launches})==2
    assert all(row['start']['method']=='thread/start' and row['home']==str(home) for row in launches)
    assert all(row['user_home']==str(user_home) for row in launches)
    assert all('resume' not in row['argv'] for row in launches)
    assert {path:path.read_bytes() for path in originals}==originals
    assert [item.name for item in records.calls()]==[call]
    assert not (records.directory(call)/'execution-observation.json').exists()
    assert sentinel.read_text()=='original-home-no-credentials'
    assert not (root/'native-homes/001/context-001').exists()
    assert budget.audit_used_steps(root)==budget.used_steps(root)==before+1
    assert accepted_budget.read(root)['continuation_count']==1
    assert execution.validate_records(root,1)==[record,successor]
    assert native.wait_native(root,1)==result
    assert len((work/'work/native-launches.jsonl').read_text().splitlines())==2
