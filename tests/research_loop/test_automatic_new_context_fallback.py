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


def mechanical_recovery_backend(monkeypatch):
    """Declare a source-only peer; this does not qualify a Codex executable."""
    class MechanicalRecovery(backends.Codex):
        name = 'mechanical_recovery_fixture'

        def __init__(self, settings, *, schema_transport=None):
            # This source peer models transport selection only. Native startup
            # is intercepted before execution; no Codex launcher is qualified.
            super().__init__(settings)
            if schema_transport not in {None, 'scientific_task', 'native_flag', 'prompt'}:
                raise ValueError('Unsupported mechanical fixture response transport')
            self.supports_native_schema_flag = True
            self.schema_transport = 'native_flag'
            self.active_schema_transport = schema_transport or self.schema_transport

        @property
        def complete_authorship(self):
            return False

        @staticmethod
        def authorship_scope(binding):
            return False

        def recovery_capability(self, kind):
            supported = kind in {'automatic_recovery', 'format_fallback', 'resume', 'technical_restart'}
            return dict(status='supported' if supported else 'unsupported', mechanism='source_fixture')

        def for_job(self, job):
            selected = super().for_job(job)
            return type(self)(selected.settings, schema_transport=selected.active_schema_transport)

    monkeypatch.setitem(backends._PROVIDERS, MechanicalRecovery.name, MechanicalRecovery)
    return MechanicalRecovery.name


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
    ('work_repair', 'stop', 'automatic_recovery_special_scope_unavailable'),
])
def test_other_obstacles_still_refuse_new_context(tmp_path, monkeypatch, blocked, action, reason):
    # Review category is covered by the valid review-scope positive cases below;
    # a hand-built malformed formal job is not a recovery permission boundary.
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
    monkeypatch.setattr(continuation, '_launcher_limits', lambda *_:pytest.fail('session launcher is not required'))
    monkeypatch.setattr(continuation, '_task_view', lambda root, step, inventory, retained:retained)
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
    return c.read(stale), ('\nFrozen resume brief: ' in prompts[-1][0] or native.NEW_CONTEXT_INSTRUCTION in prompts[-1][0])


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
    monkeypatch.setattr(continuation, '_automatic_session_from_facts', lambda *_,**kw:dict(thread_id='original', home='original'))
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
        saved_checkpoint=c.read(record / 'checkpoint.json'),policy={})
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
        accepted_anchor=anchor,saved_checkpoint=None,
        source_outcome=dict(native_failure=native_recovery.classify(
            dict(type='turn.failed',code='invalid_api_key'))))
    with pytest.raises(ValueError,match='explicit original scope'):
        continuation.validate_reentry_from_facts(root,dict(step=1),dict(intent,native_home_mode='retained',
            native_home=str(old)),old,**facts)
    continuation.validate_reentry_from_facts(root,dict(step=1),intent,old,**facts)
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
# real turn must start a fresh thread in the same dedicated scientific home.
NEW_THREAD_CODEX = r'''import json,os,pathlib,shlex,subprocess,sys
try:
 import tomllib
except ModuleNotFoundError:
 import tomli as tomllib
args=sys.argv[1:];work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE'])
home=pathlib.Path(os.environ['CODEX_HOME'])
assert not (home/'sentinel').exists() and os.environ['CODEX_SQLITE_HOME']==str(home)
assert not os.path.lexists(home/'auth.json')
assert not {'CODEX_API_KEY','OPENAI_API_KEY','CODEX_ACCESS_TOKEN'} & os.environ.keys()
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
   displayOrder=len(hooks),matcher=None,
   enabled=True,isManaged=False,trustStatus='untrusted',currentHash='sha256:'+'0'*64,
   source='sessionFlags',sourcePath='/<session-flags>/config.toml',handlerType='command',
   command=handler['command'],timeoutSec=handler['timeout'],additionalContextLimit=handler.get('additionalContextLimit'),
   **{'async':handler.get('async',False)}))
 send(dict(id=request['id'],result=dict(data=[dict(cwd=str(work),hooks=hooks,warnings=[],errors=[])])))
 raise SystemExit(0)
assert request['method']=='thread/start',request
start=request['params'];assert start['cwd']==str(work) and start['approvalPolicy']=='never'
assert start['model']=='fixture-no-model' and start['sandbox']=='workspace-write'
assert config['cli_auth_credentials_store']=='file'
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
brief=json.loads((work/'work/science-resume.json').read_text())
assert json.dumps(brief,ensure_ascii=False,separators=(',',':')) in prompt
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
@pytest.mark.parametrize('repoint_launcher', [False, True])
def test_controller_new_thread_retains_frozen_codex_home_and_unknown_original(
        tmp_path, monkeypatch, remote_registry, repoint_launcher):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Mechanical continuation only; no scientific qualification.')
    home=tmp_path/'original-native-home';home.mkdir()
    user_home=tmp_path/'user-home';user_home.mkdir();monkeypatch.setenv('HOME',str(user_home))
    sentinel=home/'sentinel';sentinel.write_text('original-home-no-credentials')
    monkeypatch.setenv('CODEX_HOME',str(home))
    launcher=tmp_path/'codex'
    original_launcher=tmp_path/'codex-v1' if repoint_launcher else launcher
    original_launcher.write_text('#!'+sys.executable+'\n'+NEW_THREAD_CODEX);original_launcher.chmod(0o700)
    if repoint_launcher:launcher.symlink_to(original_launcher)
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
    assert settings['codex_store']['login']==str(home)
    home=Path(settings['codex_store']['home'])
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
            monkeypatch.setenv('CODEX_HOME', str(tmp_path/'changed-home'))
            monkeypatch.setenv('CODEX_ACCESS_TOKEN', 'personal-fixture')
            if repoint_launcher:
                replacement=tmp_path/'codex-v2'
                replacement.write_text('#!'+sys.executable+'\n'+NEW_THREAD_CODEX);replacement.chmod(0o700)
                launcher.unlink();launcher.symlink_to(replacement)
                original_launcher.unlink()
                assert continuation.validate_launcher(root,1)==limits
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


@pytest.mark.parametrize('role,draft_kind', [
    ('H', 'missing'), ('W', 'missing'), ('A', 'missing'), ('E', 'missing'),
    ('final_a', 'missing'),
    ('W', 'leak_path'), ('W', 'leak_secret'), ('W', 'public_draft'),
])
def test_output_repair_new_context_projects_original_draft_across_scopes(tmp_path, monkeypatch, role, draft_kind):
    # Scope admission owns the role/final boundary; draft projection has no
    # role branch. Exercise each scope and each distinct projection outcome.
    root, repair_rec = session_lost(tmp_path, monkeypatch)
    first = root / 'native-evidence/001'
    repair_rec = first / 'continuations/001'
    repair_rec.mkdir(parents=True)
    actual_role = 'A' if role == 'final_a' else role
    job = dict(role=actual_role, step=1, **({'final_only': True} if role == 'final_a' else {}))
    c.write(root / 'jobs/001.json', job)
    if role == 'final_a':
        monkeypatch.setattr(budget, 'final_a_barrier', lambda *_: dict(step=1, seq=1))
        marker = dict(seq=1, record=dict(path='control-ledger/000001.json'))
        slice_anchor = dict(role='A', final_return=marker)
    else:
        slice_anchor = dict(role=actual_role)
    c.write(first / 'native-intent.json', dict(step=1, task_ref=c.record_ref(root / 'jobs/001.json'), budget_slice=slice_anchor))
    raw_path = first / 'science-output.json'
    if draft_kind == 'missing':
        raw_ref = None
        c.write(repair_rec / 'checkpoint.json', dict(science=dict(status='present'),
            resume_brief=dict(version=1, scientific_summary='brief without draft')))
    else:
        text = (f'bad json referencing {root}/secret' if draft_kind == 'leak_path'
            else 'Authorization: Bearer sk-live-secret-token-123456' if draft_kind == 'leak_secret'
            else '{"partial_answer": 42')
        raw_path.write_text(text, encoding='utf-8')
        raw_ref = c.file_ref(raw_path)
    out0 = dict(returncode=0, stop_reason=None, terminal_observed=True, cleanup='observed_group_cleaned',
        output_status='missing' if draft_kind == 'missing' else 'present',
        raw_ref=raw_ref, usage=dict(unknown_steps=[]))
    c.write(first / 'native-outcome.json', out0)
    req = dict(source_attempt=0, code='missing_output' if draft_kind == 'missing' else 'invalid_science_json',
        diagnostic='Repair response.', outcome_ref=c.record_ref(first / 'native-outcome.json'), raw_ref=raw_ref)
    repair_intent = dict(step=1, attempt=1, continuation_kind='repair', output_repair=req,
        task_ref=c.record_ref(root / 'jobs/001.json'), budget_slice=slice_anchor)
    c.write(repair_rec / 'native-intent.json', repair_intent)
    binding = execution.identity(root, 1, 1)
    for name in ('runner-process.json', 'native-process.json'):
        c.write(repair_rec / name, dict(task_ref=binding, boot_id='original-boot',
            pid=200, start_ticks=200, pgid=200, sid=200, ppid=99))
    c.write(repair_rec / 'native-outcome.json', dict(outcome('invalid_api_key'), execution_processes={
        name: c.record_ref(repair_rec / name) for name in ('runner-process.json', 'native-process.json')},
        thread_id='lost'))
    monkeypatch.setattr(execution, 'records', lambda *_: [first, repair_rec])

    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'retry' and decision['new_context'] == 'automatic_session_unavailable'
    projection,content=continuation._acquire_repair_source_projection(root,1,[first,repair_rec],
        repair_intent,settings=continuation.configuration_updates.for_step(root,1))
    assert projection['status']==('unverified_author_draft' if draft_kind=='public_draft' else 'source_unavailable')
    if draft_kind!='public_draft':
        assert str(root).encode() not in content and b'sk-live-secret' not in content


def interrupted_output_repair(tmp_path, monkeypatch, draft_kind, *, retained_session=False):
    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective.md'; objective.write_text('Repair original response safely.')
    launcher = tmp_path / 'codex'; launcher.write_text('#!/bin/sh\nexit 0\n'); launcher.chmod(0o700)
    options = dict(workspace='workspace-write', network=False, web='disabled', subagents=False)
    defaults = backends.selected(dict(native_launcher_argv=[str(launcher)], native_options=options)).default_resume_policy()
    if retained_session:defaults['policy']['max_attempts']=1
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, defaults['launcher'], max_tokens=10000, max_seconds=120,
        max_steps=6, model='fixture-no-model', reasoning_effort='high', search_policy=None,
        native_options=options, resume_policy=defaults['policy'],
        node_budget_policy={r: dict(max_observed_tokens=1000, max_seconds=30) for r in 'HWAE'})
    c.write(root / 'host-started.json', budget.clock_stamp()); budget.transition(root, 'advance', 'repair-new-context')
    job = c.build_job(root, 1, 'W', [])
    first = execution.origin(root, 1); work = c.workspace(root, 1)
    settings = c.settings(root, job)
    anchor0 = budget.accept_node(root, job)
    intent0 = dict(step=1, task_ref=c.record_ref(root / 'jobs/001.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        **profiles.binding(settings, job), budget_slice=anchor0)
    accepted_budget.accept_native(root, 1, first, intent0)
    meter0 = dict(input_tokens=7, cached_input_tokens=0, output_tokens=3)
    c.write(first / 'usage.json', meter0)
    raw_path = first / 'science-output.json'
    draft_bytes = (None if draft_kind == 'missing'
        else json.dumps(dict(leaked=str(root))).encode('utf-8') if draft_kind == 'leak_path'
        else b'{"partial_scientific_draft": 99')
    if draft_bytes is not None:
        raw_path.write_bytes(draft_bytes)
        raw_ref = c.file_ref(raw_path)
    else:
        raw_ref = None
    report0 = dict(budget.node_report(root, job, intent0, meter0), usage_observed=True)
    out0 = dict(returncode=0, stop_reason=None, terminal_observed=True, cleanup='observed_group_cleaned',
        output_status='missing' if draft_kind == 'missing' else 'present', raw_ref=raw_ref,
        usage=dict(unknown_steps=[]), metering=dict(coverage='terminal'), budget_slice=report0)
    c.write(first / 'native-outcome.json', out0)
    accepted_budget.accept_terminal(root, 1, first, meter=meter0, unknown=False)

    req = continuation.output_request(root, 1, first, inventory=None, source_attempt=0, verify_task=False)
    for name in ('runner-process.json', 'native-process.json'):
        c.write(first / name, dict(task_ref=execution.identity(root, 1, 0), boot_id=budget.clock_stamp()['boot_id'],
            pid=999999998, start_ticks=1, pgid=999999998, sid=999999998, ppid=1))
    repair_rec = first / 'continuations/001'; repair_rec.mkdir(parents=True)
    budget.transition(root, 'advance', 'repair-attempt')
    anchor1 = budget.accept_continuation(root, job, [first], output_repair=req)
    repair_intent = dict(step=1, attempt=1, continuation_kind='repair',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profiles.binding(settings, job),
        task_ref=c.record_ref(root / 'jobs/001.json'), root_intent_ref=c.record_ref(first / 'native-intent.json'),
        previous=execution.proof(first), budget_slice=anchor1, output_repair=req)
    if retained_session:
        repair_intent['session'] = dict(thread_id='repair-original',
            home=str(execution.home_from_intent(root,1,intent=intent0,policy=settings['resume_policy'])))
    accepted_budget.accept_native(root, 1, repair_rec, repair_intent)
    binding1 = execution.identity(root, 1, 1)
    for name in ('runner-process.json', 'native-process.json'):
        c.write(repair_rec / name, dict(task_ref=binding1, boot_id=budget.clock_stamp()['boot_id'],
            pid=999999999, start_ticks=2, pgid=999999999, sid=999999999, ppid=1))
    meter1 = dict(input_tokens=5, cached_input_tokens=0, output_tokens=2)
    c.write(repair_rec / 'usage.json', meter1)
    report1 = dict(budget.node_report(root, job, repair_intent, meter1), usage_observed=True)
    out1 = dict(returncode=1, native_started=True, terminal_observed=False,
        stop_reason='native_failure_event', cleanup='observed_group_cleaned',
        native_failure=native_recovery.classify(dict(type='turn.failed', code='invalid_api_key')),
        execution_processes={name: c.record_ref(repair_rec / name) for name in ('runner-process.json', 'native-process.json')},
        budget_slice=report1, usage=dict(unknown_steps=[]))
    if retained_session:
        from scidiscovery.research_loop.native_usage import stream_binding
        (repair_rec/'native.jsonl').write_text('{"type":"turn.failed","code":"invalid_api_key"}\n')
        out1.update(thread_id='repair-original',native_activity_observed=True,
            native_stream=stream_binding(repair_rec/'native.jsonl'))
    c.write(repair_rec / 'native-outcome.json', out1)
    if draft_kind == 'missing':
        c.write(repair_rec / 'checkpoint.json', dict(science=dict(status='present'),
            resume_brief=dict(version=1, scientific_summary='brief without draft')))

    if draft_kind=='removed':raw_path.unlink()
    return root, job, first, repair_rec, req, raw_ref, draft_bytes, settings


def test_missing_output_repair_keeps_retained_session_after_operator_cap(tmp_path, monkeypatch):
    root,job,first,source,req,_,_,settings=interrupted_output_repair(
        tmp_path,monkeypatch,'missing',retained_session=True)
    original=c.read(source/'native-intent.json')
    assert settings['resume_policy']['max_attempts']==1
    acquired=[]
    def retained(self,value,workspace,home):
        assert value==original['session'] and workspace==c.workspace(root,1)
        assert str(home)==value['home']
        acquired.append(value)
    monkeypatch.setattr(backends.Codex,'validate_resume_session',retained)
    outcome=c.native_outcome(source)
    assert outcome.get('native_identity',{}).get('session') is None
    stop=continuation.technical_stop(root,job,source,outcome)
    assert stop['recovery_available'] and stop['session_available']
    assert stop['new_context'] is False and len(acquired)==1
    originals={path:path.read_bytes() for path in (first/'native-outcome.json',
        source/'native-intent.json',source/'native-outcome.json')}
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kw:{})
    options=dict(after_interrupt=True,expected_attempt=stop['expected_attempt'],
        native_intent_ref=stop['native_intent_ref'],new_context=stop['new_context'])
    continuation.start(root,1,**options)
    resumed=c.read(first/'continuations/002/native-intent.json')
    assert resumed['context_mode']=='same_session' and resumed['continuation_kind']=='reentry'
    assert resumed['session']==original['session'] and len(acquired)==2
    assert resumed['output_repair']==req and resumed['scope_source_ref']==stop['native_intent_ref']
    assert resumed['budget_slice']['previous_tokens']>=original['budget_slice']['previous_tokens']
    continuation.start(root,1,**options)
    assert launched==[(root,1,2)] and len(acquired)==2
    assert {path:path.read_bytes() for path in originals}==originals


def complete_recovered_output_repair(root, job, intent, *, invalid_output=False):
    """Write a stopped mechanical successor, then use real acceptance/publication."""
    record=execution.origin(root,job['step'])/'continuations'/f'{intent["attempt"]:03d}'
    binding=c.record_ref(record/'native-intent.json')
    for name in ('runner-process.json','native-process.json'):
        c.write(record/name,dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
            pid=999999997,start_ticks=3,pgid=999999997,sid=999999997,ppid=1))
    payload=dict(summary='Recovered response retains the missing-draft limitation.',
        scientific_result='No scientific result is inferred from the missing original draft.',
        limitations=['The original response draft is unavailable; this is a mechanical fixture.'],
        implementation_selection=None)
    if job['role']=='W':
        payload.update(stage_intent='decision',mechanism_findings=None,
            candidate_nominations=None,consultation_question=None)
    else:
        payload.update(search_plan=None,next_action='wait',
            route_reason='The fixture retains the unavailable scientific evidence limitation.')
    if invalid_output:(record/'science-output.json').write_text('{"incomplete":')
    else:c.write(record/'science-output.json',payload)
    meter=dict(input_tokens=11,cached_input_tokens=0,output_tokens=4)
    c.write(record/'usage.json',meter)
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,
        native_started=True,terminal_observed=True,cleanup='observed_group_cleaned',
        output_status='present',raw_ref=c.file_ref(record/'science-output.json'),
        execution_processes={name:c.record_ref(record/name)
            for name in ('runner-process.json','native-process.json')},
        budget_slice=dict(budget.node_report(root,job,intent,meter),usage_observed=True),
        usage=dict(unknown_steps=[]),metering=dict(coverage='terminal')))
    originals={record/name:(record/name).read_bytes() for name in (
        'native-intent.json','native-outcome.json','usage.json','science-output.json')}
    inventory=c.accept_current_inventory(root,job['step'])
    sealed=c.seal_result_from_inventory(root,job['step'],inventory=inventory)
    assert sealed['scientific_result']==payload['scientific_result']
    assert (execution.origin(root,job['step'])/'result-identity.json').exists()
    assert {path:path.read_bytes() for path in originals}==originals
    assert inventory.native_outcome['budget_slice']['observed_tokens']==(
        intent['budget_slice']['previous_tokens']+meter['input_tokens']+meter['output_tokens'])
    accepted=accepted_budget.native_attempt(root,job['step'],record)
    assert accepted['status']=='closed' and accepted['meter']==meter
    return record,inventory


def test_repair_chain_observes_one_source_once(tmp_path,monkeypatch):
    from pathlib import Path
    raw=tmp_path/'science-output.json';raw.write_text('original draft')
    request=dict(source_attempt=0)
    intents=[{},dict(output_repair=request),dict(output_repair=request)]
    receipts=[(tmp_path,{},dict(output_status='present'),None,False)]
    lstat=Path.lstat
    probes=[]
    def observed(path,*args,**kwargs):
        result=lstat(path,*args,**kwargs)
        if path==raw:
            probes.append(path)
            raw.unlink()
        return result
    monkeypatch.setattr(Path,'lstat',observed)
    sources=c._repair_source_facts(intents,receipts)
    assert probes==[raw]
    assert sources[1]==sources[2]
    assert sources[1]['raw_present'] and sources[1]['raw_ref']['size_bytes']==len('original draft')


@pytest.mark.parametrize('new_context,draft_kind',[
    (False,'missing'), (True,'removed'), (False,'leak_path'), (True,'public_draft')])
def test_recovered_output_repair_completes_and_seals_without_original_draft(
        tmp_path,monkeypatch,new_context,draft_kind):
    root,job,first,source,req,_,_,_=interrupted_output_repair(
        tmp_path,monkeypatch,draft_kind,retained_session=not new_context)
    original=c.read(source/'native-intent.json')
    if not new_context:
        monkeypatch.setattr(backends.Codex,'validate_resume_session',lambda *args:None)
    originals={path:path.read_bytes() for path in (first/'native-intent.json',
        first/'native-outcome.json',first/'usage.json',source/'native-intent.json',
        source/'native-outcome.json',source/'usage.json')}
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    intent=continuation._reenter_locked(root,1,explicit=True,expected_attempt=1,
        native_intent_ref=c.record_ref(source/'native-intent.json'),new_context=new_context)
    assert launched==[(root,1,2)] and intent['output_repair']==req
    assert intent['budget_slice']['previous_tokens']>=original['budget_slice']['previous_tokens']+7
    current,inventory=complete_recovered_output_repair(root,job,intent)
    assert inventory.chain==[first,source,current]
    assert inventory.intents[1]['output_repair']==inventory.intents[2]['output_repair']==req
    assert {path:path.read_bytes() for path in originals}==originals
    if draft_kind in {'removed','missing'}:assert not (first/'science-output.json').exists()


@pytest.mark.parametrize('draft_kind',['removed','public_draft'])
def test_reentry_projection_consumes_explicit_owner_fact_before_candidate_status(
        tmp_path,monkeypatch,draft_kind):
    root,job,first,source,_,_,_,settings=interrupted_output_repair(
        tmp_path,monkeypatch,draft_kind)
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    intent=continuation._reenter_locked(root,1,explicit=True,expected_attempt=1,
        native_intent_ref=c.record_ref(source/'native-intent.json'),new_context=True)
    original=c.read(source/'native-intent.json')
    args=dict(saved=c.read(source/'interruption.json'),original=original,settings=settings,
        source_session=None,accepted_anchor=intent['budget_slice'],
        prior_paths=[first,source],prior_intents=[c.read(first/'native-intent.json'),original],
        repair_valid=True)
    def forbidden(*args,**kwargs):pytest.fail('Consumer reopened owner projection facts')
    monkeypatch.setattr(continuation,'_repair_source_projection_spec',forbidden)
    monkeypatch.setattr(c,'read',forbidden)
    if draft_kind=='public_draft':
        bad=dict(intent,repair_source_projection=continuation._missing_repair_source_projection(0)[0])
        with pytest.raises(ValueError,match='exact public source projection'):
            continuation.validate_reentry_from_facts(root,job,bad,source,**args,
                accepted_intent=bad,repair_projection=intent['repair_source_projection'])
        continuation.validate_reentry_from_facts(root,job,intent,source,**args,
            repair_projection=intent['repair_source_projection'])
    else:
        # An exact accepted missing-evidence projection remains frozen even
        # when draft bytes become available after its admission.
        (first/'science-output.json').write_bytes(b'newly available draft')
        continuation.validate_reentry_from_facts(root,job,intent,source,**args,accepted_intent=intent)


@pytest.mark.parametrize('fault',['changed_source','invalid_current'])
def test_repair_completion_keeps_existing_source_and_current_science_checks(
        tmp_path,monkeypatch,fault):
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    root,job,first,source,_,_,_,_=interrupted_output_repair(
        tmp_path,monkeypatch,'public_draft' if fault=='changed_source' else 'removed')
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    intent=continuation._reenter_locked(root,1,explicit=True,expected_attempt=1,
        native_intent_ref=c.record_ref(source/'native-intent.json'),new_context=True)
    if fault=='changed_source':
        (first/'science-output.json').write_text('changed original draft identity with a different byte size')
        with pytest.raises(ValueError,match='Accepted repair raw original changed'):
            complete_recovered_output_repair(root,job,intent)
    else:
        with pytest.raises(OutputRepairRequired):
            complete_recovered_output_repair(root,job,intent,invalid_output=True)
    assert not (first/'result-identity.json').exists()


@pytest.mark.parametrize('draft_kind', ['missing', 'removed', 'leak_path', 'public_draft'])
def test_reenter_locked_output_repair_new_context_projects_draft_or_missing_evidence(tmp_path, monkeypatch, draft_kind):
    root, job, first, repair_rec, req, raw_ref, draft_bytes, settings = interrupted_output_repair(
        tmp_path, monkeypatch, draft_kind)
    work = c.workspace(root,1)
    raw_path = first/'science-output.json'
    launched = []
    monkeypatch.setattr(runtime, 'start', lambda *args: launched.append(args))
    target_ref = c.record_ref(repair_rec / 'native-intent.json')

    reentry = continuation._reenter_locked(root, 1, explicit=True, expected_attempt=1,
        native_intent_ref=target_ref, new_context=True)
    assert launched == [(root, 1, 2)]
    assert reentry['output_repair'] == req
    assert reentry['scope_source_ref'] == target_ref
    expected=dict(version=1,path='work/repair-source-output.json',source_attempt=0,
        **(dict(raw_ref=raw_ref,status='unverified_author_draft') if draft_kind=='public_draft'
            else dict(status='source_unavailable')))
    assert reentry['repair_source_projection']==expected
    assert execution.validate_records(root, 1) == [first, repair_rec, first / 'continuations/002']

    projected = native.write_repair_source_projection(root, 1, work, reentry, settings=settings)
    assert projected == work / 'work/repair-source-output.json'
    if draft_kind=='public_draft':assert projected.read_bytes()==draft_bytes
    else:
        assert c.read(projected)['status']=='source_unavailable'
        assert str(root) not in projected.read_text()
        if draft_kind=='leak_path':assert raw_path.read_bytes()==draft_bytes
        else:assert not raw_path.exists()
    assert (projected.stat().st_mode & 0o777) == 0o400
    prompt, _, _ = native.render_scientific_request(job, dict(step=1, role='W'), reentry,
        backend_name='codex', instruction_transport='flag')
    if draft_kind!='public_draft':
        if draft_kind=='removed':
            diagnostic=projected.read_bytes()
            raw_path.write_bytes(draft_bytes)
            with monkeypatch.context() as frozen:
                frozen.setattr(continuation,'_acquire_repair_source_projection',
                    lambda *args,**kw:pytest.fail('Frozen missing evidence reopened draft projection'))
                assert execution.validate_records(root,1)==[first,repair_rec,first/'continuations/002']
                continuation.validate_repair(root,1,reentry,prior_record=repair_rec,
                    prior_intents=[c.read(first/'native-intent.json'),c.read(repair_rec/'native-intent.json')])
                native.write_repair_source_projection(root,1,work,reentry,settings=settings)
            assert projected.read_bytes()==diagnostic
        return

    # Post-reentry tampering of the original draft refuses BEFORE launch.
    raw_path.write_bytes(b'tampered draft')
    with pytest.raises(continuation.ResumeUnavailable, match='worker_resume_repair_source_unavailable'):
        native.write_repair_source_projection(root, 1, work, reentry, settings=settings)


@pytest.mark.parametrize('scope,role', [
    ('formal_review', 'A'),
    ('delivery_review', 'A'),
    ('delivery_correction', 'W'),
    ('final_a', 'A'),
])
def test_valid_review_closeout_and_final_a_permit_automatic_new_context_fallback(tmp_path, monkeypatch, scope, role):
    from scidiscovery.research_loop import shared_input_views
    root, record = session_lost(tmp_path, monkeypatch)
    step = 2 if scope in {'delivery_review', 'delivery_correction'} else 1
    if step == 2:
        record2 = root / 'native-evidence/002'
        record.rename(record2)
        c.write(record2 / 'native-outcome.json', dict(c.read(record2 / 'native-outcome.json'),
            execution_processes={name: c.record_ref(record2 / name) for name in ('runner-process.json', 'native-process.json')}))
        record = record2
        monkeypatch.setattr(execution, 'records', lambda *_: [record])
        monkeypatch.setattr(execution, 'origin', lambda *_: record)
    job = dict(role=role, step=step)
    if scope == 'formal_review':
        job['formal_review'] = dict(subject='fixture')
        job['evidence_return'] = dict(kind='formal_review', request='review')
    elif scope in {'delivery_review', 'delivery_correction'}:
        job['research_strategy_version'] = 3
        job['evidence_return'] = dict(kind=scope, step=1,
            corrections_used=0 if scope == 'delivery_review' else 1)
    elif scope == 'final_a':
        job['final_only'] = True
        monkeypatch.setattr(budget, 'final_a_barrier', lambda *_: dict(step=1, seq=1))
        c.write(record / 'native-intent.json', dict(budget_slice=dict(
            role='A', final_return=dict(seq=1, record=dict(path='control-ledger/000001.json')))))
    c.write(root / f'jobs/{step:03d}.json', job)
    work = c.workspace(root, step)
    c.write(work / 'science-task.json', dict(step=step, role=role))
    monkeypatch.setattr(shared_input_views, 'validate_task_from_facts',
        lambda j, t: None if t == dict(step=j['step'], role=j['role']) else (_ for _ in ()).throw(ValueError('invalid task')))

    decision = continuation.automatic_decision(root, step)
    assert decision['action'] == 'retry' and decision['new_context'] == 'automatic_session_unavailable'

    # Task acceptance owns review qualification. Recovery does not reload the
    # public task or introduce another permission check based on review kind.
    monkeypatch.setattr(shared_input_views, 'validate_task_from_facts',
        lambda *args: pytest.fail('Automatic recovery repeated task acceptance'))
    assert continuation.automatic_decision(root, step) == decision



@pytest.mark.parametrize('failure_kind,draft_kind,retained_home', [
    ('not_accepted', 'public_draft', False),
    ('not_accepted', 'public_draft', True),
    ('format_fallback', 'public_draft', False),
    ('format_fallback', 'public_draft', True),
    ('not_accepted', 'missing', False),
    ('not_accepted', 'leak_path', False),
    pytest.param('not_accepted', 'removed', False, marks=pytest.mark.process_e2e),
    pytest.param('not_accepted', 'removed', True, marks=pytest.mark.process_e2e),
])
def test_startup_retry_output_repair_projects_public_evidence_and_binds_native_home(
        tmp_path, monkeypatch, failure_kind, draft_kind, retained_home):
    # Both startup mechanisms bind both home policies. Projection reads only
    # the original draft; restored-source launches retain both home branches.
    import stat
    from pathlib import Path
    from scidiscovery.research_loop.native_usage import stream_binding

    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Recover startup output repair safely.')
    launcher = tmp_path / 'fake-codex'
    launcher.write_text('#!/bin/sh\nexit 0\n')
    launcher.chmod(0o700)
    options = dict(workspace='workspace-write', network=False, web='disabled', subagents=False)
    backend = mechanical_recovery_backend(monkeypatch)
    raw_policy = dict(max_attempts=1, protocol='codex_exec_resume', usage_scope='turn',
        output_repair=True, automatic_recovery=native_recovery.policy(
            dict(max_attempts=8, initial_backoff_seconds=0)))
    if retained_home:
        home = tmp_path / 'codex-home'
        home.mkdir()
        raw_policy.update(output_only=True, native_home=str(home))
    else:
        home = None
    prepared_launcher = [str(launcher)]

    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, prepared_launcher, max_tokens=500, max_seconds=120,
        max_steps=4, model='fixture-no-model', reasoning_effort='high', search_policy=None,
        native_backend=backend, native_options=options, resume_policy=raw_policy,
        node_budget_mode='soft', node_budget_policy={role: dict(max_observed_tokens=200, max_seconds=30)
            for role in 'HWAE'})
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'startup output repair fixture')
    job = c.build_job(root, 1, 'H', [])
    settings = c.settings(root, job)
    record = execution.origin(root, 1)
    work = c.workspace(root, 1)
    c.write(record / 'science-result.schema.json', c.result_schema('H', settings['handoff_protocol'],
        **c.response_options(job)))

    boot_id = budget.clock_stamp()['boot_id']
    anchor0 = budget.accept_node(root, job)
    intent0 = dict(step=1, task_ref=c.record_ref(root / 'jobs/001.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profiles.binding(settings, job),
        budget_slice=anchor0)
    accepted_budget.accept_native(root, 1, record, intent0)
    m0 = dict(input_tokens=5, cached_input_tokens=0, output_tokens=2)
    for offset, name in enumerate(('runner-process.json', 'native-process.json')):
        pid = 999990000 + offset
        c.write(record / name, dict(task_ref=execution.identity(root, 1, 0), boot_id=boot_id,
            pid=pid, start_ticks=1 + offset, pgid=pid, sid=pid, ppid=1))
    c.write(record / 'usage.json', m0)
    draft_text = '{"partial_answer": 42'
    if draft_kind == 'missing':
        raw_ref = None
    else:
        text = f'leak {root}/secret' if draft_kind == 'leak_path' else draft_text
        (record / 'science-output.json').write_text(text, encoding='utf-8')
        raw_ref = c.file_ref(record / 'science-output.json')
    c.write(record / 'native-outcome.json', dict(native_backend=backend,
        returncode=0, stop_reason=None, terminal_observed=True,
        cleanup='observed_group_cleaned', output_status='missing' if draft_kind == 'missing' else 'present',
        raw_ref=raw_ref, execution_processes={name: c.record_ref(record / name)
            for name in ('runner-process.json', 'native-process.json')},
        budget_slice=dict(budget.node_report(root, job, intent0, m0), usage_observed=True),
        usage=dict(unknown_steps=[]), metering=dict(coverage='terminal')))
    accepted_budget.accept_terminal(root, 1, record, meter=m0, unknown=False)

    req = continuation.output_request(root, 1, record, inventory=None, source_attempt=0, verify_task=False)
    budget.transition(root, 'advance', 'output_repair')
    anchor1 = budget.accept_continuation(root, job, [record], output_repair=req)
    repair_rec = record / 'continuations/001'
    repair_rec.mkdir(parents=True)
    repair_home = str(execution.home_from_intent(root, 1, intent=intent0, policy=settings.get('resume_policy') or {}))
    session_path = Path(repair_home) / 'sessions/original.jsonl'
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_bytes(b'mechanical fixture session metadata\n')
    session_binding = stream_binding(session_path)
    session = dict(source='native_metadata_hooks', thread_id='repair-orig',
        home=repair_home, workspace=str(work), path=str(session_path), profile='original',
        identity=session_binding['identity'], offset=session_binding['size_bytes'])
    intent1 = dict(step=1, attempt=1, continuation_kind='repair',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profiles.binding(settings, job),
        task_ref=c.record_ref(root / 'jobs/001.json'), root_intent_ref=c.record_ref(record / 'native-intent.json'),
        previous=execution.proof(record), session=session, budget_slice=anchor1, output_repair=req)
    accepted_budget.accept_native(root, 1, repair_rec, intent1)
    for offset, name in enumerate(('runner-process.json', 'native-process.json')):
        pid = 999990010 + offset
        c.write(repair_rec / name, dict(task_ref=execution.identity(root, 1, 1), boot_id=boot_id,
            pid=pid, start_ticks=10 + offset, pgid=pid, sid=pid, ppid=1))
    if failure_kind == 'not_accepted':
        event = dict(type='turn.failed', error=dict(code='rate_limit_exceeded', accepted=False))
        (repair_rec / 'native.jsonl').write_text(json.dumps(event) + '\n')
        out1 = dict(native_backend=backend, returncode=1, native_started=True, terminal_observed=False, native_activity_observed=False,
            thread_id=None, stop_reason='native_failure_event', cleanup='observed_group_cleaned',
            native_failure=native_recovery.classify(event), native_stream=stream_binding(repair_rec / 'native.jsonl'),
            execution_processes={name: c.record_ref(repair_rec / name)
                for name in ('runner-process.json', 'native-process.json')},
            usage=dict(unknown_steps=[]), metering=dict(coverage='unknown'))
    else:
        event = dict(type='turn.failed', error=dict(code='invalid_json_schema', status=400, param='text.format'))
        assert backends.selected(settings).format_rejection(event)
        (repair_rec / 'native.jsonl').write_text(json.dumps(event) + '\n')
        out1 = dict(native_backend=backend, returncode=1, native_started=True, terminal_observed=False, native_activity_observed=False,
            thread_id='repair-orig', stop_reason='native_failure_event', cleanup='observed_group_cleaned',
            native_schema_transport='native_flag', native_format_rejected=True,
            native_failure=native_recovery.classify(event),
            native_identity=dict(home=repair_home, path=session['path'], session=session),
            native_stream=stream_binding(repair_rec / 'native.jsonl'),
            execution_processes={name: c.record_ref(repair_rec / name)
                for name in ('runner-process.json', 'native-process.json')},
            usage=dict(unknown_steps=[]), metering=dict(coverage='unknown'))
    # Unknown billing retains its cumulative consumption receipt without
    # inventing a usage.json meter for the failed repair transport.
    out1['budget_slice'] = dict(budget.node_report(root, job, intent1,
        dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)), usage_observed=False)
    c.write(repair_rec / 'native-outcome.json', out1)
    accepted_budget.accept_terminal(root, 1, repair_rec, meter=None, unknown=True)
    if draft_kind=='removed':(record/'science-output.json').unlink()

    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'retry'
    assert decision['startup_retry'] is True
    assert decision.get('format_fallback', False) is (failure_kind == 'format_fallback')
    launched = []
    monkeypatch.setattr(runtime, 'start', lambda *args: launched.append(args))
    intent2 = continuation.automatic_start(root, 1, decision)
    rec2 = record / 'continuations/002'
    assert launched == [(root, 1, 2)]
    assert intent2['continuation_kind'] == 'automatic_recovery'
    assert intent2['context_mode'] == 'new_context'
    assert intent2['automatic_recovery']['startup_retry'] is True
    assert intent2['automatic_recovery'].get('format_fallback', False) is (failure_kind == 'format_fallback')
    assert 'session' not in intent2
    assert intent2['repair_source_projection']['source_attempt'] == 0
    assert intent2['science_resume'] == continuation.new_context_brief(None)
    if retained_home:
        assert intent2['native_home'] == str(home)
        assert intent2['native_home_mode'] == 'retained'
    else:
        assert intent2['native_home'] == str(root / 'native-homes/001/context-002')
        assert 'native_home_mode' not in intent2
    assert execution.validate_records(root, 1) == [record, repair_rec, rec2]

    if draft_kind=='public_draft':
        owner_projection=intent2['repair_source_projection']
        bad=dict(intent2,repair_source_projection=continuation._missing_repair_source_projection(0)[0])
        with monkeypatch.context() as consumer:
            consumer.setattr(continuation,'_repair_source_projection_spec',
                lambda *args,**kw:pytest.fail('Consumer ignored explicit owner projection'))
            with pytest.raises(ValueError,match='exact public source projection'):
                continuation.validate_automatic(root,1,bad,prior_record=repair_rec,
                    prior_intents=[intent0,intent1],accepted_intent=bad,
                    repair_projection=owner_projection)

    with pytest.raises(ValueError):
        bad = dict(intent2)
        bad.pop('repair_source_projection')
        continuation.validate_automatic(root, 1, bad, prior_record=repair_rec, prior_intents=[intent0, intent1])
    with pytest.raises(ValueError):
        continuation.validate_automatic(root, 1, dict(intent2, context_mode='same_session'),
            prior_record=repair_rec, prior_intents=[intent0, intent1])
    with pytest.raises(ValueError):
        continuation.validate_automatic(root, 1, dict(intent2, native_home=str(tmp_path / 'wrong-home')),
            prior_record=repair_rec, prior_intents=[intent0, intent1])

    if draft_kind=='removed':
        # Reuse the existing fake Codex wire with a real native subprocess.
        # The accepted missing-source view survives a subsequently restored
        # draft through launch, owner acceptance and final scientific seal.
        from test_default_cli_output_repair import NATIVE
        launcher.write_text('#!'+sys.executable+'\n'+NATIVE)
        c.write(launcher.with_name('launcher-config.json'),dict(default_home=False,fault='missing-source-recovery'))
        (record/'science-output.json').write_text(draft_text)
        c.write(rec2/'runner-process.json',dict(task_ref=c.record_ref(rec2/'native-intent.json'),
            boot_id=boot_id,pid=999990020,start_ticks=20,pgid=999990020,sid=999990020,ppid=1))
        backend_type=type(backends.selected(settings))
        # This peer supplies transport only; scientific namespace qualification
        # belongs to the separate standard native execution tests.
        monkeypatch.setattr(backend_type,'initial_notice',lambda *args:dict(status='unavailable',reason='source_fixture'))
        monkeypatch.setattr(backend_type,'load_launch_facts',lambda *args,**kw:{})
        monkeypatch.setattr(backend_type,'wrap_launch',lambda self,args,facts:args)
        with monkeypatch.context() as frozen:
            frozen.setattr(continuation,'_acquire_repair_source_projection',
                lambda *args,**kw:pytest.fail('Frozen missing evidence requalified restored draft'))
            native.run_native(root,1,2)
            outcome2=c.native_outcome(rec2)
            assert outcome2['native_started'] is True and outcome2['terminal_observed'] is True
            assert outcome2['returncode']==0 and outcome2['stop_reason'] is None
            assert c.read(work/'work/repair-source-output.json')['status']=='source_unavailable'
            inventory=c.accept_current_inventory(root,1)
            sealed=c.seal_result_from_inventory(root,1,inventory=inventory)
        assert sealed['scientific_result']=='No scientific qualification is asserted.'
        assert (record/'science-output.json').read_text()==draft_text
        assert (record/'result-identity.json').exists()
        accepted=accepted_budget.native_attempt(root,1,rec2)
        assert accepted['status']=='closed'
        assert accepted['meter']==dict(input_tokens=10,cached_input_tokens=3,output_tokens=4)
        assert outcome2['budget_slice']['observed_tokens']>=intent2['budget_slice']['previous_tokens']+14
        assert (work/'work/launches').read_text().splitlines()==['exec']
        return
    def stop_prelaunch(*args, **kwargs):
        raise RuntimeError('prelaunch_ok')
    monkeypatch.setattr(native, '_shared_view_context', stop_prelaunch)
    with pytest.raises(RuntimeError, match='^prelaunch_ok$'):
        native.run_native(root, 1, 2)
    assert c.read(rec2 / 'native-outcome.json')['limitation'] == 'prelaunch_ok'
    projected = work / 'work/repair-source-output.json'
    if draft_kind=='public_draft':assert projected.read_text(encoding='utf-8')==draft_text
    else:
        assert c.read(projected)['status']=='source_unavailable'
        assert str(root) not in projected.read_text()
        prompt,_,_=native.render_scientific_request(job,dict(step=1,role='H'),intent2,
            backend_name='codex',instruction_transport='flag')
    assert stat.S_IMODE(projected.stat().st_mode) == 0o400
    assert (work / 'work/science-resume.json').exists()


@pytest.mark.parametrize('scope_kind,draft_kind', [
    ('formal_review','missing'), ('delivery_correction','leak_path'),
    ('author_closeout','public_draft')])
def test_composite_review_or_author_plus_output_repair_retains_missing_draft(
        tmp_path, monkeypatch, scope_kind, draft_kind):
    from scidiscovery.research_loop import author_closeout

    root, _ = session_lost(tmp_path, monkeypatch)
    first = root / 'native-evidence/001'
    repair_rec = first / 'continuations/001'
    repair_rec.mkdir(parents=True)
    if scope_kind == 'formal_review':
        job = dict(role='A', step=1, formal_review=True)
    elif scope_kind == 'delivery_correction':
        job = dict(role='W', step=1, purpose='delivery_correction')
    else:
        job = dict(role='W', step=1)
        monkeypatch.setattr(author_closeout, 'validate_intent', lambda *a, **kw: dict(scope='author_closeout_only'))
    c.write(root / 'jobs/001.json', job)
    c.write(first / 'native-intent.json', dict(step=1, task_ref=c.record_ref(root / 'jobs/001.json'),
        budget_slice=dict(role=job['role'])))
    raw_path = first / 'science-output.json'
    if draft_kind == 'missing':
        raw_ref = None
    else:
        text = f'leak {root}/secret' if draft_kind == 'leak_path' else '{"partial_answer": 42'
        raw_path.write_text(text, encoding='utf-8')
        raw_ref = c.file_ref(raw_path)
    out0 = dict(returncode=0, stop_reason=None, terminal_observed=True, cleanup='observed_group_cleaned',
        output_status='missing' if draft_kind == 'missing' else 'present', raw_ref=raw_ref,
        usage=dict(unknown_steps=[]))
    c.write(first / 'native-outcome.json', out0)
    req = dict(source_attempt=0, code='missing_output' if draft_kind == 'missing' else 'invalid_science_json',
        diagnostic='Repair response.', outcome_ref=c.record_ref(first / 'native-outcome.json'), raw_ref=raw_ref)
    repair_intent = dict(step=1, attempt=1, continuation_kind='repair', output_repair=req,
        task_ref=c.record_ref(root / 'jobs/001.json'), budget_slice=dict(role=job['role']))
    if scope_kind == 'author_closeout':
        repair_intent['author_closeout'] = dict(path='host-recovery/author-closeout/001.json')
    c.write(repair_rec / 'native-intent.json', repair_intent)
    binding = execution.identity(root, 1, 1)
    for name in ('runner-process.json', 'native-process.json'):
        c.write(repair_rec / name, dict(task_ref=binding, boot_id='original-boot',
            pid=200, start_ticks=200, pgid=200, sid=200, ppid=99))
    c.write(repair_rec / 'native-outcome.json', dict(outcome('invalid_api_key'), execution_processes={
        name: c.record_ref(repair_rec / name) for name in ('runner-process.json', 'native-process.json')},
        thread_id='lost'))
    monkeypatch.setattr(execution, 'records', lambda *_: [first, repair_rec])

    selected = continuation.automatic_decision(root, 1)
    assert selected['action']=='retry' and selected['new_context']=='automatic_session_unavailable'


def test_repair_source_projection_blocks_private_host_dirs_and_allows_benign_dots(tmp_path, monkeypatch):
    from pathlib import Path

    inst = tmp_path / 'instance'
    inst.mkdir()
    monkeypatch.chdir(inst)
    root = Path('.')
    external_home = tmp_path / 'external-native-home'
    external_home.mkdir()
    settings = dict(resume_policy=dict(output_only=True, output_repair=True, native_home=str(external_home)))
    first = root / 'native-evidence/001'
    first.mkdir(parents=True)
    prior_intent = dict(output_repair=dict(source_attempt=0, code='invalid_science_json'))
    draft_path = first / 'science-output.json'

    for bad_text in (
        './host-recovery/author-closeout/001.json',
        'host-runtime/socket',
        'host-delivery/action.json',
        'execution-authority/token.json',
        f'session at {external_home}/rollout.jsonl',
    ):
        draft_path.write_text(bad_text, encoding='utf-8')
        prior_intent['output_repair']['raw_ref'] = c.file_ref(draft_path)
        c.write(first / 'native-outcome.json', dict(returncode=0, stop_reason=None, terminal_observed=True,
            cleanup='observed_group_cleaned', output_status='present', raw_ref=c.file_ref(draft_path),
            usage=dict(unknown_steps=[])))
        spec,content=continuation._acquire_repair_source_projection(
            root,1,[first],prior_intent,settings=settings)
        assert spec['status']=='source_unavailable' and bad_text.encode() not in content
        assert json.loads(content)['status']=='source_unavailable'

    benign = '{"loss": 1.5, "partial": "v2.0"'
    draft_path.write_text(benign, encoding='utf-8')
    prior_intent['output_repair']['raw_ref'] = c.file_ref(draft_path)
    c.write(first / 'native-outcome.json', dict(returncode=0, stop_reason=None, terminal_observed=True,
        cleanup='observed_group_cleaned', output_status='present', raw_ref=c.file_ref(draft_path),
        usage=dict(unknown_steps=[])))
    spec, raw_bytes = continuation._acquire_repair_source_projection(
        root, 1, [first], prior_intent, settings=settings)
    assert spec is not None and spec['source_attempt'] == 0
    assert raw_bytes == benign.encode('utf-8')
    assert continuation._repair_source_projection_spec(root, 1, [first], prior_intent, settings=settings) == spec


@pytest.mark.parametrize('supplied,private', [(False, True), (True, True), (True, False)])
def test_repair_projection_consumes_owner_settings_without_private_fallback(
        tmp_path, monkeypatch, supplied, private):
    root=tmp_path/'instance'
    source=root/'native-evidence/001'
    source.mkdir(parents=True)
    private_home='/custom/operator-only/native-cache'
    raw=source/'science-output.json'
    raw.write_text(private_home if private else '{"public_draft": 42}')
    ref=c.file_ref(raw)
    original=dict(output_repair=dict(source_attempt=0,raw_ref=ref))
    monkeypatch.setattr(c,'native_outcome',lambda record:dict(output_status='present',raw_ref=ref))
    def unavailable(*args,**kwargs):
        raise OSError('effective settings unavailable')
    monkeypatch.setattr(continuation.configuration_updates,'for_step',unavailable)
    settings=dict(resume_policy=dict(native_home=private_home))
    projection,content=continuation._acquire_repair_source_projection(root,1,[source],original,
        settings=settings if supplied else None)
    if supplied and not private:
        assert projection['source_attempt']==0 and projection['raw_ref']==ref
        assert content==raw.read_bytes()
    else:
        assert projection['status']=='source_unavailable' and private_home.encode() not in content
    assert raw.read_text()==(private_home if private else '{"public_draft": 42}')
    # Missing optional projection policy cannot become a role recovery veto.
    stopped=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event')
    assert continuation._native_failure_scope(dict(role='H'),dict(budget_slice={}),stopped)


def retain_context_failure(root, record, code, *, unknown=False, missing_diagnostic=False):
    """Publish an abnormal native exit with exact, absent process identities."""
    from scidiscovery.research_loop.native_usage import stream_binding
    job=c.read(root/'jobs/001.json')
    intent=c.read(record/'native-intent.json')
    binding=execution.identity(root,1,intent.get('attempt',0))
    for offset,name in enumerate(('runner-process.json','native-process.json')):
        pid=1_999_990_000+intent.get('attempt',0)*10+offset
        c.write(record/name,dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
            pid=pid,start_ticks=1,pgid=pid,sid=pid,ppid=1))
    event=dict(type='error',error=dict(code=code))
    (record/'native.jsonl').write_text(json.dumps(event)+'\n')
    diagnostic=(dict(phase='event_stream' if unknown else 'turn_completion',
        code=code if code=='native_turn_stalled' else 'native_execution_stopped',
        original_call_state='unknown' if unknown else 'terminal',thread_bound=True,turn_bound=True)
        if code in {'native_turn_stalled','native_session_payload_invalid'} and not missing_diagnostic else None)
    value=dict(native_started=True,returncode=1,terminal_observed=False,native_activity_observed=True,
        stop_reason='native_failure_event',cleanup='observed_group_cleaned',thread_id='original-thread',
        native_failure=native_recovery.classify(event),technical_diagnostic=diagnostic,
        execution_processes={name:c.record_ref(record/name) for name in ('runner-process.json','native-process.json')},
        native_stream=stream_binding(record/'native.jsonl'),metering=dict(coverage='unknown'),
        usage=dict(unknown_steps=[1]),budget_slice=dict(budget.node_report(root,job,intent,
            dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)),usage_observed=False))
    c.write(record/'native-outcome.json',value)
    accepted_budget.accept_terminal(root,1,record,meter=None,unknown=True)
    return value


def context_failure_instance(tmp_path,monkeypatch,code,*,unknown=False,missing_diagnostic=False):
    """Retain one accepted failure for independent recovery validation."""
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Continue the same bounded scientific task.')
    launcher=tmp_path/'fake-codex';launcher.write_text('#!/bin/sh\nexit 0\n');launcher.chmod(0o700)
    backend=mechanical_recovery_backend(monkeypatch)
    policy=dict(max_attempts=1,protocol='codex_exec_resume',usage_scope='turn',output_repair=True,
        automatic_recovery=native_recovery.policy(dict(max_attempts=8,initial_backoff_seconds=0)))
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,[str(launcher)],max_tokens=500,max_seconds=120,max_steps=4,
        model='fixture-no-model',reasoning_effort='high',search_policy=None,native_backend=backend,
        native_options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False),
        resume_policy=policy,node_budget_mode='soft',
        node_budget_policy={role:dict(max_observed_tokens=200,max_seconds=30) for role in 'HWAE'})
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','context reset fixture')
    job=c.build_job(root,1,'H',[]);settings=c.settings(root,job)
    record=execution.origin(root,1)
    c.write(record/'science-result.schema.json',c.result_schema('H',settings['handoff_protocol'],**c.response_options(job)))
    original=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,**profiles.binding(settings,job),
        budget_slice=budget.accept_node(root,job))
    accepted_budget.accept_native(root,1,record,original)
    retain_context_failure(root,record,code,unknown=unknown,missing_diagnostic=missing_diagnostic)
    return root,job,record,original,settings


@pytest.mark.parametrize('code,unknown,reason,check_current_session',[
    ('native_turn_stalled',False,'automatic_turn_stalled',True),
    ('native_turn_stalled',True,'automatic_turn_stalled',True),
    ('native_session_payload_invalid',False,'automatic_context_poisoned',False)])
def test_context_failure_resets_available_session_once_and_validates_reentry_and_automatic(
        tmp_path,monkeypatch,code,unknown,reason,check_current_session):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,code,unknown=unknown)
    probes=[]
    def available(*args):
        probes.append(args)
        return dict(thread_id='original-thread')
    monkeypatch.setattr(continuation,'_automatic_session',available)
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    decision=continuation.automatic_decision(root,1)
    if unknown:
        assert decision['action']=='stop' and decision['reason']=='automatic_recovery_original_call_unknown'
        assert launched==[] and not (record/'continuations/001').exists()
        return
    assert probes and decision['action']=='retry' and decision['new_context']==reason
    assert decision['startup_retry'] is False
    assert decision['reason']==('native_turn_stalled' if code=='native_turn_stalled' else 'native_context_poisoned')
    before={name:(record/name).read_bytes() for name in ('native-intent.json','native-outcome.json','native.jsonl')}
    intent=continuation.automatic_start(root,1,decision)
    assert launched==[(root,1,1)]
    assert intent['context_reason']==reason and intent['context_mode']=='new_context'
    assert intent['explicit_recovery'] is True and intent['recovery_new_context'] is True
    assert intent['automatic_recovery']['action']=='retry' and intent.get('session') is None
    assert native_recovery.counters([original,intent])==dict(continues=0,retries=1,wait_seconds=0.)
    continuation.validate_reentry(root,job,intent,record,
        saved=c.read(record/'interruption.json'),original=original,settings=settings,
        source_session=None,accepted_anchor=intent['budget_slice'],
        saved_checkpoint=continuation.stopped_checkpoint(record))
    def validate(candidate,prior_record=record,prior_intents=None):
        continuation.validate_automatic(root,1,candidate,prior_record=prior_record,
            prior_intents=[original] if prior_intents is None else prior_intents,
            accepted_intent=None if check_current_session else candidate,
            check_current_session=check_current_session)
    validate(intent)
    for changes in (dict(context_reason='automatic_session_unavailable'),
            dict(recovery_new_context=False),dict(context_mode='same_session'),
            dict(continuation_kind='automatic_recovery'),dict(session={'thread_id':'forged-thread'}),
            dict(native_home=str(tmp_path/'forged-home')),dict(science_resume={'status':'forged'})):
        with pytest.raises(ValueError):
            validate(dict(intent,**changes))
    assert all((record/name).read_bytes()==raw for name,raw in before.items())
    successor=record/'continuations/001'
    # Both failure kinds share the single reset allowance, including a cross-kind repeat.
    repeated=('native_session_payload_invalid' if code=='native_turn_stalled' else 'native_turn_stalled')
    retain_context_failure(root,successor,repeated)
    stopped=continuation.automatic_decision(root,1)
    assert stopped['action']=='stop' and stopped['reason']=='automatic_recovery_context_reset_limit'
    second=dict(intent,attempt=2,
        context_reason=('automatic_context_poisoned' if repeated=='native_session_payload_invalid'
            else 'automatic_turn_stalled'),
        automatic_recovery=dict(action='retry',reason=('native_context_poisoned'
            if repeated=='native_session_payload_invalid' else 'native_turn_stalled'),
            startup_retry=False,source_attempt=1,counters=native_recovery.counters([original,intent]),
            wait_seconds=0.))
    with pytest.raises(ValueError,match='original bounded failure'):
        validate(second,prior_record=successor,prior_intents=[original,intent])
    assert not (record/'continuations/002').exists()




@pytest.mark.parametrize('code,category,reason',[
    ('native_turn_stalled','incomplete','automatic_turn_stalled'),
    ('native_session_payload_invalid','permanent','automatic_context_poisoned')])
def test_context_reset_obeys_shared_retry_and_wait_limits(code,category,reason):
    failure=dict(terminal_observed=False,native_failure=native_recovery.classify(dict(type='error',code=code)),
        technical_diagnostic=dict(phase='turn_completion',code='native_execution_stopped',
            original_call_state='terminal',thread_bound=True,turn_bound=True))
    assert failure['native_failure']['category']==category
    assert failure['native_failure']['codes']==[code]
    assert native_recovery.context_reset_reason(failure)==reason
    used=dict(continues=0,retries=0,wait_seconds=0.)
    def decide(limits,**kwargs):
        return native_recovery.decision(failure,native_recovery.policy(limits),used,
            session_available=True,**kwargs)
    assert decide({},new_context_available=False)['reason']=='automatic_recovery_context_reset_unavailable'
    assert decide({},new_context_available=True,context_reset_used=True)['reason']=='automatic_recovery_context_reset_limit'
    assert decide(dict(max_attempts=0),new_context_available=True)['reason']=='automatic_recovery_attempt_limit'
    assert decide(dict(max_retries=0),new_context_available=True)['reason']=='automatic_recovery_retry_limit'
    used['wait_seconds']=1.
    assert decide(dict(initial_backoff_seconds=0,max_backoff_seconds=0,max_wait_seconds=0),
        new_context_available=True)['reason']=='automatic_recovery_wait_limit'
    failure['native_failure']['codes'].append('usage_limit_exceeded')
    assert decide({},new_context_available=True)['reason']=='provider_quota_exhausted'


@pytest.mark.parametrize('code,state',[
    ('native_turn_stalled',None), ('native_session_payload_invalid','not_submitted')])
def test_context_reset_requires_positive_terminal_proof_for_source_and_decisions(
        tmp_path,monkeypatch,code,state):
    root,_,record,_,_=context_failure_instance(tmp_path,monkeypatch,code,missing_diagnostic=state is None)
    value=c.native_outcome(record)
    if state is not None:
        value['technical_diagnostic']=dict(phase='event_stream',code='native_execution_stopped',
            original_call_state=state,thread_bound=True,turn_bound=True)
        c.write(record/'native-outcome.json',value)
    assert not native_recovery.recoverable_source(value)
    used=dict(continues=0,retries=0,wait_seconds=1.)
    # Missing terminal proof wins over availability, repeated resets and limits.
    selected=native_recovery.decision(value,
        native_recovery.policy(dict(max_attempts=0,max_retries=0,
            initial_backoff_seconds=0,max_backoff_seconds=0,max_wait_seconds=0)),used,
        session_available=True,new_context_available=False,context_reset_used=True)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:dict(thread_id='original-thread'))
    selected=continuation.automatic_decision(root,1)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    assert not (record/'continuations/001').exists()


def test_unknown_call_stall_stops_and_terminal_stall_resets_once():
    used=dict(continues=0,retries=0,wait_seconds=0.)
    limits=native_recovery.policy({})
    diagnostic=dict(phase='event_stream',code='native_turn_stalled',original_call_state='unknown',
        thread_bound=True,turn_bound=True)
    value=dict(terminal_observed=False,cleanup='observed_group_cleaned',stop_reason='native_failure_event',
        technical_diagnostic=diagnostic,native_failure=None)
    assert native_recovery.context_reset_reason(value)=='automatic_turn_stalled'
    selected=native_recovery.decision(value,limits,used,session_available=True,new_context_available=True)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    value['native_failure']=native_recovery.classify(dict(type='error',code='native_turn_stalled'))
    assert not native_recovery.recoverable_source(value)
    selected=native_recovery.decision(value,limits,used,session_available=True,new_context_available=True)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    value['technical_diagnostic']=dict(diagnostic,phase='turn_completion',original_call_state='terminal')
    assert native_recovery.recoverable_source(value)
    selected=native_recovery.decision(value,limits,used,session_available=True,new_context_available=True)
    assert selected['action']=='retry' and selected['new_context']=='automatic_turn_stalled'
    selected=native_recovery.decision(value,limits,dict(used,retries=1),session_available=True,
        new_context_available=True,context_reset_used=True)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_context_reset_limit'
    value['cleanup']='cleanup_unknown'
    assert not native_recovery.recoverable_source(value)
    value['technical_diagnostic']=dict(diagnostic,code='native_terminal_unreported')
    selected=native_recovery.decision(value,limits,used,session_available=True,new_context_available=True)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'


@pytest.mark.parametrize('check_current_session',[True,False])
def test_format_fallback_rejects_unknown_original_call_live_and_historically(
        tmp_path,monkeypatch,check_current_session):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,'invalid_json_schema')
    value=c.native_outcome(record)
    value.update(native_format_rejected=True,native_schema_transport='native_flag',
        native_activity_observed=False)
    c.write(record/'native-outcome.json',value)
    session=dict(thread_id='original-thread')
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:session)
    decision=continuation.automatic_decision(root,1)
    assert decision['action']=='retry' and decision['format_fallback'] is True
    request={key:decision[key] for key in ('action','reason','source_attempt','counters','startup_retry')}
    request.update(format_fallback=True,wait_seconds=0.)
    intent=dict(attempt=1,session=session,automatic_recovery=request)
    continuation.validate_automatic(root,1,intent,prior_record=record,prior_intents=[original],
        settings=settings,job=job)

    value['technical_diagnostic']=dict(phase='event_stream',code='native_turn_stalled',
        original_call_state='unknown',thread_bound=True,turn_bound=True)
    c.write(record/'native-outcome.json',value)
    assert continuation.format_source(root,1,record)['format_rejected'] is True
    monkeypatch.setattr(continuation,'_automatic_session',
        lambda *args:pytest.fail('Unknown original call probed a replacement session'))
    selected=continuation.automatic_decision(root,1)
    assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    with pytest.raises(ValueError,match='Automatic recovery differs from its original bounded failure'):
        continuation.validate_automatic(root,1,intent,prior_record=record,prior_intents=[original],
            settings=settings,job=job,accepted_intent=None if check_current_session else intent,
            check_current_session=check_current_session)


@pytest.mark.parametrize('validation,code,defect',[
    ('wrapper','native_turn_stalled','reason_mismatch'),
    ('wrapper','native_session_payload_invalid','reason_mismatch'),
    ('wrapper','native_turn_stalled','unknown_call'),
    ('wrapper','native_turn_stalled','missing_outcome'),
    ('wrapper','native_turn_stalled','missing_outcome_session_unavailable_label'),
    ('wrapper','native_turn_stalled','missing_diagnostic'),
    ('wrapper','native_turn_stalled','not_submitted'),
    ('wrapper','native_turn_stalled','session_unavailable_label'),
    ('owner_facts','native_turn_stalled','reason_mismatch'),
    ('owner_facts','native_turn_stalled','unknown_call'),
    ('owner_facts','native_turn_stalled','missing_outcome'),
    ('historical_facts','native_session_payload_invalid','reason_mismatch'),
    ('historical_facts','native_turn_stalled','not_submitted'),
    ('historical_facts','native_turn_stalled','missing_outcome'),
])
def test_reentry_rejects_forged_or_unknown_context_reset_source(
        tmp_path,monkeypatch,validation,code,defect):
    # Cover every source defect at the wrapper and weak proof, changed identity,
    # and missing originals at each independent fact acquisition entry.
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,code)
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:dict(thread_id='original-thread'))
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    intent=continuation.automatic_start(root,1,continuation.automatic_decision(root,1))
    args=dict(saved=c.read(record/'interruption.json'),original=original,settings=settings,
        source_session=None,accepted_anchor=intent['budget_slice'],
        saved_checkpoint=continuation.stopped_checkpoint(record))
    value=c.native_outcome(record)
    validator=continuation.validate_reentry if validation=='wrapper' else continuation.validate_reentry_from_facts
    if validation=='owner_facts':
        args.update(source_outcome=value,prior_paths=[record])
    elif validation=='historical_facts':
        args.update(accepted_intent=intent,prior_intents=[original])
    validator(root,job,intent,record,**args)
    automatic_args=dict(prior_record=record,prior_intents=[original],settings=settings,job=job,
        accepted_intent=intent if validation=='historical_facts' else None,
        check_current_session=validation!='historical_facts')
    continuation.validate_automatic(root,1,intent,**automatic_args)
    if defect in {'reason_mismatch','session_unavailable_label'}:
        other=('automatic_session_unavailable' if defect=='session_unavailable_label' else
            'automatic_context_poisoned' if intent['context_reason']=='automatic_turn_stalled'
            else 'automatic_turn_stalled')
        intent=dict(intent,context_reason=other)
        if validation=='historical_facts':args['accepted_intent']=intent
    elif defect in {'unknown_call','missing_diagnostic','not_submitted'}:
        # Preserve the reset reason so only the lack of terminal proof refuses it.
        value['technical_diagnostic']=(None if defect=='missing_diagnostic' else
            dict(phase='event_stream',code='native_terminal_unreported',
                original_call_state='not_submitted' if defect=='not_submitted' else 'unknown',
                thread_bound=True,turn_bound=True))
        assert native_recovery.context_reset_reason(value)==intent['context_reason']
        c.write(record/'native-outcome.json',value)
        with pytest.raises(ValueError,match='Automatic recovery source is not an eligible unfinished task'):
            continuation.validate_automatic(root,1,intent,**automatic_args)
    else:
        (record/'native-outcome.json').unlink()
        if validation=='owner_facts':args['source_outcome']=None
        if defect=='missing_outcome_session_unavailable_label':
            intent=dict(intent,context_reason='automatic_session_unavailable')
            if validation=='historical_facts':args['accepted_intent']=intent
    with pytest.raises(ValueError,match='Automatic new-context reentry changed its original scope'):
        validator(root,job,intent,record,**args)


@pytest.mark.parametrize('validation,first_code,next_code',[
    ('wrapper','native_turn_stalled','native_turn_stalled'),
    ('owner_facts','native_turn_stalled','native_session_payload_invalid'),
    ('historical_facts','native_session_payload_invalid','native_turn_stalled')])
def test_reentry_rejects_second_context_reset_from_retained_history(
        tmp_path,monkeypatch,validation,first_code,next_code):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,first_code)
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:dict(thread_id='original-thread'))
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    intent=continuation.automatic_start(root,1,continuation.automatic_decision(root,1))
    successor=record/'continuations/001'
    value=retain_context_failure(root,successor,next_code)
    saved=c.read(record/'interruption.json')
    anchor=dict(intent['budget_slice'],advance_seconds=saved['advance_seconds'],
        previous_tokens=saved['budget_slice']['observed_tokens'],
        previous_seconds=saved['budget_slice']['advance_seconds'])
    second=dict(intent,attempt=2,context_reason=native_recovery.context_reset_reason(value),
        interruption=dict(path=str(successor/'interruption.json')),budget_slice=anchor,
        native_home=str(root/'native-homes/001/context-002'),
        automatic_recovery=dict(action='retry',reason=('native_turn_stalled'
            if next_code=='native_turn_stalled' else 'native_context_poisoned'),
            source_attempt=1,counters=native_recovery.counters([original,intent]),
            startup_retry=False,wait_seconds=0.))
    args=dict(saved=saved,original=intent,settings=settings,source_session=None,
        accepted_anchor=anchor,saved_checkpoint=continuation.stopped_checkpoint(successor))
    validator=continuation.validate_reentry if validation=='wrapper' else continuation.validate_reentry_from_facts
    if validation=='owner_facts':
        args.update(source_outcome=value,prior_paths=[record,successor])
    elif validation=='historical_facts':
        args.update(accepted_intent=second,prior_intents=[original,intent])
    with pytest.raises(ValueError,match='Automatic new-context reentry changed its original scope'):
        validator(root,job,second,successor,**args)


@pytest.mark.parametrize('code,state,prior_reset',[
    ('native_turn_stalled',None,True),
    ('native_session_payload_invalid','not_submitted',False),
    ('native_turn_stalled','terminal',False),
    ('native_session_payload_invalid','terminal',True)])
def test_format_fallback_cannot_bypass_reset_proof_or_single_reset_cap(
        tmp_path,monkeypatch,code,state,prior_reset):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,code)
    session=dict(thread_id='original-thread')
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:session)
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    history=[original]
    if prior_reset:
        first=continuation.automatic_start(root,1,continuation.automatic_decision(root,1))
        history.append(first)
        record=record/'continuations/001'
        retain_context_failure(root,record,code)
    value=c.native_outcome(record)
    value.update(native_format_rejected=True,native_schema_transport='native_flag',
        native_activity_observed=False)
    value['technical_diagnostic']=(None if state is None else dict(phase='turn_completion',
        code='native_execution_stopped',original_call_state=state,thread_bound=True,turn_bound=True))
    c.write(record/'native-outcome.json',value)
    assert continuation.format_source(root,1,record)['format_rejected'] is True
    selected=continuation.automatic_decision(root,1)
    if state!='terminal':
        assert selected['action']=='stop' and selected['reason']=='automatic_recovery_original_call_unknown'
    elif prior_reset:
        assert selected['action']=='stop' and selected['reason']=='automatic_recovery_context_reset_limit'
    else:
        assert selected['action']=='retry'
        assert selected['new_context']==native_recovery.context_reset_reason(value)
        assert not selected.get('format_fallback')
    forged=dict(attempt=len(history),session=session,automatic_recovery=dict(action='retry',
        reason='native_format_unsupported',format_fallback=True,startup_retry=False,
        source_attempt=len(history)-1,counters=native_recovery.counters(history),wait_seconds=0.))
    for live in (True,False):
        with pytest.raises(ValueError,match='Automatic recovery differs from its original bounded failure'):
            continuation.validate_automatic(root,1,forged,prior_record=record,prior_intents=history,
                settings=settings,job=job,check_current_session=live,
                accepted_intent=None if live else forged)


def test_live_automatic_validation_probes_session_before_accepting_new_context(tmp_path,monkeypatch):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,'invalid_api_key')
    unavailable_session(monkeypatch)
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    forged=continuation.automatic_start(root,1,continuation.automatic_decision(root,1))
    assert forged['context_reason']=='automatic_session_unavailable' and 'session' not in forged
    probes=[]
    def available(*args):
        probes.append(args)
        return dict(thread_id='original-thread')
    monkeypatch.setattr(continuation,'_automatic_session',available)
    with pytest.raises(ValueError,match='Automatic recovery changed its original session'):
        continuation.validate_automatic(root,1,forged,prior_record=record,prior_intents=[original],
            settings=settings,job=job,check_current_session=True)
    assert probes
    # The exact accepted historical admission keeps its original availability facts.
    monkeypatch.setattr(continuation,'_automatic_session',
        lambda *args:pytest.fail('Historical new-context admission probed a mutable session'))
    continuation.validate_automatic(root,1,forged,prior_record=record,prior_intents=[original],
        settings=settings,job=job,check_current_session=False,accepted_intent=forged)


def test_owner_interruption_rejects_unknown_call_even_for_stall(tmp_path):
    value=dict(technical_diagnostic=dict(phase='event_stream',code='native_turn_stalled',
        original_call_state='unknown',thread_bound=True,turn_bound=True),
        native_failure=native_recovery.classify(dict(type='error',code='native_turn_stalled')))
    with pytest.raises(continuation.ResumeUnavailable,match='unexpected_recovery_original_call_unknown'):
        continuation._owner_interruption_proof(tmp_path,{},value,budget.clock_stamp())


@pytest.mark.parametrize('code,state',[
    ('native_turn_stalled',None), ('native_session_payload_invalid','not_submitted')])
def test_owner_interruption_requires_terminal_diagnostic_for_context_reset(tmp_path,code,state):
    value=dict(cleanup='observed_group_cleaned',stop_reason='native_failure_event',
        native_failure=native_recovery.classify(dict(type='error',code=code)),
        technical_diagnostic=(None if state is None else dict(phase='event_stream',
            code='native_execution_stopped',original_call_state=state,thread_bound=True,turn_bound=True)))
    with pytest.raises(continuation.ResumeUnavailable,match='unexpected_recovery_original_call_unknown'):
        continuation._owner_interruption_proof(tmp_path,{},value,budget.clock_stamp())


@pytest.mark.parametrize('chain_defect',['empty','short','wrong_prior'])
def test_reentry_rejects_context_reset_history_slice_mismatch(tmp_path,monkeypatch,chain_defect):
    root,job,record,original,settings=context_failure_instance(tmp_path,monkeypatch,'native_turn_stalled')
    monkeypatch.setattr(continuation,'_automatic_session',lambda *args:dict(thread_id='original-thread'))
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    intent=continuation.automatic_start(root,1,continuation.automatic_decision(root,1))
    value=c.native_outcome(record)
    saved=c.read(record/'interruption.json')
    prior=tmp_path/'noncanonical-prior'
    candidate=dict(intent,attempt=2,interruption=dict(path=str(prior/'interruption.json')),
        native_home=str(root/'native-homes/001/context-002'))
    chain=([] if chain_defect=='empty' else [record] if chain_defect=='short'
        else [record,record/'continuations/001'])
    calls=[]
    monkeypatch.setattr(execution,'records',lambda *args:calls.append(args) or chain)
    with pytest.raises(ValueError,match='Automatic new-context reentry changed its original scope'):
        continuation.validate_reentry_from_facts(root,job,candidate,prior,saved=saved,original=original,
            settings=settings,source_session=None,accepted_anchor=candidate['budget_slice'],
            source_outcome=value,final_boundary=(False,False))
    assert calls==[(root,1)]


def test_live_work_recovery_validation_probes_unavailable_current_session(tmp_path,monkeypatch):
    record=execution.origin(tmp_path,1)
    original=dict(budget_slice={})
    session=dict(thread_id='original-thread')
    repair=dict(source_attempt=0,code='worker_delivery_incomplete')
    settings=dict(resume_policy=dict(automatic_recovery=native_recovery.policy({})))
    intent=dict(attempt=1,session=session,work_repair=repair,automatic_recovery=dict(
        action='continue',reason='worker_delivery_incomplete',startup_retry=False,source_attempt=0,
        counters=dict(continues=0,retries=0,wait_seconds=0.),wait_seconds=0.))
    monkeypatch.setattr(continuation,'automatic_source',lambda *args:dict(terminal_observed=True))
    monkeypatch.setattr(continuation,'_accepted_repair_request',lambda *args:repair)
    probes=[]
    def unavailable(*args):
        probes.append(args)
        raise continuation.ResumeUnavailable('worker_resume_metadata_unavailable')
    monkeypatch.setattr(continuation,'_automatic_session',unavailable)
    with pytest.raises(ValueError,match='Automatic recovery differs from its original bounded failure'):
        continuation.validate_automatic(tmp_path,1,intent,prior_record=record,prior_intents=[original],
            settings=settings,job=dict(step=1,role='W'),final_boundary=(False,False))
    assert probes == [(tmp_path, 1, original, dict(terminal_observed=True), settings)]
    # Historical acceptance retains the availability granted at admission.
    monkeypatch.setattr(continuation,'_accepted_automatic_session',lambda *args,**kwargs:session)
    monkeypatch.setattr(backends,'selected',lambda *args,**kwargs:None)
    continuation.validate_automatic(tmp_path,1,intent,prior_record=record,prior_intents=[original],
        settings=settings,job=dict(step=1,role='W'),final_boundary=(False,False),
        accepted_intent=intent,check_current_session=False)
    assert len(probes)==1


def test_combined_format_failure_retains_context_poisoning_code():
    schema=native_recovery.classify(dict(type='error',code='invalid_json_schema'))
    poisoned=native_recovery.classify(dict(type='error',code='native_session_payload_invalid'))
    combined=native_recovery.combine([schema,poisoned,poisoned])
    assert combined['category']=='permanent'
    assert combined['codes']==['invalid_json_schema','native_session_payload_invalid']
    assert native_recovery.context_reset_reason(dict(native_failure=combined))=='automatic_context_poisoned'


def test_diagnostic_only_terminal_stall_is_recoverable_without_weakening_stop_gates():
    diagnostic=dict(phase='turn_completion',code='native_turn_stalled',original_call_state='terminal',
        thread_bound=True,turn_bound=True)
    value=dict(native_failure=None,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event',technical_diagnostic=diagnostic)
    assert native_recovery.recoverable_source(value)
    for changes in (dict(technical_diagnostic=None),dict(terminal_observed=True),
            dict(cleanup='cleanup_unknown'),dict(stop_reason='operator_interrupt'),
            *(dict(technical_diagnostic=dict(diagnostic,original_call_state=state))
                for state in ('unknown','not_submitted'))):
        assert not native_recovery.recoverable_source(dict(value,**changes))
