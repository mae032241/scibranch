"""Automatic recovery timing and UI projections; no native or solver execution."""
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import budget, contracts, controller, ui_saved_status, ui_view

# Current accepted-original routing is covered by
# test_consultation_continuity.test_exhausted_advice_routes_to_w_in_same_controller_run.
# The native transport consumer is exercised directly below; the retired
# SimpleNamespace route fixture lacked today's immutable job/seal contracts.


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    root = tmp_path / 'instance'
    record = root / 'native-evidence/001'
    contracts.write(root / 'jobs/001.json', dict(step=1, role='H',task_view_version=contracts.TASK_VIEW_VERSION))
    contracts.write(record / 'native-intent.json', dict(step=1))
    now = [1_800_000_000., 100., 100.]
    sleeps, phases, launches, snapshots = [], [], [], []
    limits = dict(seconds_remaining=999., time_budget_basis='active', waiting_consumes_budget=True)
    policy = dict(enabled=True, max_continues=2, max_retries=3,
        initial_backoff_seconds=30., max_backoff_seconds=300., jitter_fraction=.1, max_wait_seconds=1800.)
    decision = dict(action='retry', reason='temporary_capacity', source_attempt=0,
        source_record=str(record), delay_seconds=3., retry_after_seconds=None,
        counters=dict(continues=0, retries=1, wait_seconds=7.))

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        now[1] += seconds
        now[2] += seconds

    def stamp():
        return dict(at_unix=now[0], at_boottime=now[2], boot_id='fixture-boot')

    def snapshot(root, *, sample_stamp):
        assert sample_stamp == stamp()
        snapshots.append(dict(sample_stamp))
        return dict(limits)

    def start(actual_root, step, selected, *, inventory=None, recovery_wait):
        saved = contracts.read(record / 'automatic-recovery.json')
        assert saved['status'] == 'ready'
        assert selected == decision
        assert recovery_wait['waited_seconds'] == saved['local_wait_seconds']
        launches.append(recovery_wait)

    monkeypatch.setattr(controller, 'time', SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[1],
        CLOCK_BOOTTIME=7, clock_gettime=lambda clock: now[2], sleep=sleep))
    monkeypatch.setattr(controller, 'require_writer', lambda root: None)
    monkeypatch.setattr(controller.execution, 'record', lambda root, step, *, inventory=None: record)
    monkeypatch.setattr(controller.configuration_updates, 'for_step',
        lambda root, step, *, inventory=None: dict(resume_policy=dict(automatic_recovery=policy)))
    monkeypatch.setattr(controller.budget, 'transition', lambda root, phase, reason: phases.append((phase, reason)))
    monkeypatch.setattr(controller.budget, 'clock_stamp', stamp)
    monkeypatch.setattr(controller.budget, 'snapshot', snapshot)
    monkeypatch.setattr(controller.continuation, 'automatic_decision', lambda root, step, *, inventory=None: dict(decision))
    monkeypatch.setattr(controller.continuation, 'automatic_start', start)
    return SimpleNamespace(root=root, record=record, now=now, sleeps=sleeps, phases=phases,
        launches=launches, decision=decision, policy=policy, limits=limits, snapshots=snapshots)


@pytest.mark.parametrize('waiting_consumes_budget,seconds_remaining', [(True, 999.), (False, 2.)])
def test_backoff_counts_only_live_monotonic_wait_and_rearbitrates(
        recovery, waiting_consumes_budget, seconds_remaining):
    scene = recovery
    scene.limits.update(waiting_consumes_budget=waiting_consumes_budget, seconds_remaining=seconds_remaining)
    controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert sum(scene.sleeps) == 3.
    assert saved['local_wait_seconds'] == 3. and saved['service_wait_seconds'] == 10.
    assert saved['retry_count'] == 1 and saved['continue_count'] == 0
    assert saved['status'] == 'started' and len(scene.launches) == 1
    assert [phase for phase, _ in scene.phases] == ['waiting', 'advance']
    assert len(scene.snapshots) == 1


@pytest.mark.parametrize('basis', ['active', 'elapsed'])
def test_shared_budget_deadline_stops_multi_second_wait_from_one_snapshot(recovery, basis):
    scene = recovery
    scene.limits.update(time_budget_basis=basis, seconds_remaining=2.)
    with pytest.raises(budget.NodeBudgetUnavailable, match='wall_limit'):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert scene.sleeps == [1., 1.] and scene.launches == []
    assert saved['limitation'] == 'wall_limit' and saved['service_wait_seconds'] == 9.
    assert len(scene.snapshots) == 1


@pytest.mark.parametrize('basis', ['active', 'elapsed'])
def test_suspend_consumes_shared_time_without_fabricating_actual_service_wait(recovery, monkeypatch, basis):
    scene = recovery
    scene.limits.update(time_budget_basis=basis, seconds_remaining=5.)
    sleep = controller.time.sleep

    def suspend(seconds):
        sleep(seconds)
        scene.now[0] += 60.
        scene.now[2] += 60.  # BOOTTIME advances during suspend; MONOTONIC does not.

    monkeypatch.setattr(controller.time, 'sleep', suspend)
    with pytest.raises(budget.NodeBudgetUnavailable, match='wall_limit'):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert scene.sleeps == [1.] and scene.launches == []
    assert saved['local_wait_seconds'] == 1. and saved['service_wait_seconds'] == 8.
    assert len(scene.snapshots) == 1


def test_active_deadline_uses_boottime_when_unix_clock_changes(recovery, monkeypatch):
    scene = recovery
    scene.limits['seconds_remaining'] = 5.
    sleep = controller.time.sleep

    def change_wall_clock(seconds):
        sleep(seconds)
        scene.now[0] += 1000.

    monkeypatch.setattr(controller.time, 'sleep', change_wall_clock)
    controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    assert scene.sleeps == [1., 1., 1.] and len(scene.launches) == 1
    assert len(scene.snapshots) == 1


def test_expired_backoff_still_uses_fresh_start_admission(recovery, monkeypatch):
    scene = recovery
    admissions = []

    def deny(root, step, selected, *, inventory=None, recovery_wait):
        admissions.append(recovery_wait)
        raise budget.NodeBudgetUnavailable('token_limit')

    monkeypatch.setattr(controller.continuation, 'automatic_start', deny)
    with pytest.raises(budget.NodeBudgetUnavailable, match='token_limit'):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert len(admissions) == 1 and scene.launches == []
    assert saved['status'] == 'stopped' and saved['limitation'] == 'token_limit'
    assert saved['service_wait_seconds'] == 10. and len(scene.snapshots) == 1


def test_restart_keeps_saved_wait_and_does_not_charge_offline_gap(recovery):
    scene = recovery
    path, saved = controller._recovery_state(scene.root, 1, scene.decision)
    saved.update(local_wait_seconds=1., service_wait_seconds=8.)
    contracts.write(path, saved)
    scene.now[0] += 3000.  # The controller was absent beyond the UTC deadline.
    scene.now[1] = 2.  # A new boot's monotonic origin is unrelated.
    controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    after = contracts.read(path)
    assert scene.sleeps == []
    assert after['local_wait_seconds'] == 1. and after['service_wait_seconds'] == 8.
    assert scene.launches[0]['waited_seconds'] == 1.


def test_format_rejection_reuses_stopped_schedule_without_new_backoff(recovery,monkeypatch):
    scene=recovery
    scene.decision.update(reason='native_format_unsupported',format_fallback=True,delay_seconds=0.)
    path,saved=controller._recovery_state(scene.root,1,scene.decision)
    saved.update(status='stopped',next_attempt_at=None,local_wait_seconds=1.,service_wait_seconds=8.)
    contracts.write(path,saved)
    def no_capacity_wait(*_):
        raise AssertionError('Positive format negotiation must not invent capacity backoff')
    monkeypatch.setattr(controller,'_recovery_remaining',no_capacity_wait)
    controller._wait_automatic_recovery(scene.root,1,scene.decision,inventory=None)
    assert scene.sleeps==[] and scene.launches[0]['waited_seconds']==1.
    after=contracts.read(path)
    assert after['service_wait_seconds']==8. and after['status']=='started'


def test_pause_retains_schedule_and_prevents_recovery_launch(recovery):
    scene = recovery
    (scene.root / 'pause.request').touch()
    with pytest.raises(controller._AutomaticRecoveryUnavailable) as caught:
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    assert caught.value.status == 'paused'
    assert scene.launches == [] and scene.sleeps == []
    assert contracts.read(scene.record / 'automatic-recovery.json')['status'] == 'paused'
    assert scene.phases[-1][0] == 'paused'


def test_pause_after_partial_backoff_preserves_actual_wait(recovery, monkeypatch):
    scene = recovery
    sleep = controller.time.sleep

    def pause_after_wait(seconds):
        sleep(seconds)
        (scene.root / 'pause.request').touch()

    monkeypatch.setattr(controller.time, 'sleep', pause_after_wait)
    with pytest.raises(controller._AutomaticRecoveryUnavailable):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert saved['status'] == 'paused' and saved['next_attempt_at'] is not None
    assert saved['local_wait_seconds'] == 1. and saved['service_wait_seconds'] == 8.
    assert scene.launches == []


def test_uncomparable_utc_deadline_gets_one_bounded_wait(recovery):
    scene = recovery
    path, saved = controller._recovery_state(scene.root, 1, scene.decision)
    saved['next_attempt_at'] = 'not-a-time'
    contracts.write(path, saved)
    controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    assert sum(scene.sleeps) == scene.policy['initial_backoff_seconds']
    assert len(scene.launches) == 1


def test_stopped_unknown_schedule_retries_with_bounded_wait_without_refund(recovery, monkeypatch):
    scene = recovery
    scene.decision.update(reason='native_temporary', delay_seconds=120.)
    scene.decision['counters'].update(continues=1, retries=2, wait_seconds=13.)
    path, saved = controller._recovery_state(scene.root, 1, scene.decision)
    saved.update(status='stopped', action='stop', reason='automatic_recovery_unknown_failure',
        next_attempt_at=None, delay_seconds=0., local_wait_seconds=4., service_wait_seconds=17.)
    contracts.write(path, saved)
    # Exercise the production keyword-only inventory boundary while reusing
    # this fixture's narrow arbitration and admission stubs.
    original_decision = controller.continuation.automatic_decision
    original_start = controller.continuation.automatic_start

    def decide(root, step, *, inventory):
        assert inventory is None
        return original_decision(root, step)

    def start(root, step, selected, *, inventory, recovery_wait):
        assert inventory is None
        original_start(root, step, selected, recovery_wait=recovery_wait)

    monkeypatch.setattr(controller.continuation, 'automatic_decision', decide)
    monkeypatch.setattr(controller.continuation, 'automatic_start', start)
    controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    after = contracts.read(path)
    assert sum(scene.sleeps) == scene.policy['initial_backoff_seconds']
    assert all(0 < seconds <= 1. for seconds in scene.sleeps)
    assert after['local_wait_seconds'] == saved['local_wait_seconds'] + sum(scene.sleeps) == 34.
    assert after['service_wait_seconds'] == saved['service_wait_seconds'] + sum(scene.sleeps) == 47.
    assert after['retry_count'] == saved['retry_count'] == 2
    assert after['continue_count'] == saved['continue_count'] == 1
    assert after['action'] == 'retry' and after['reason'] == 'native_temporary'
    assert after['status'] == 'started' and len(scene.launches) == 1
    assert scene.launches[0]['waited_seconds'] == 34.  # The fixture also verifies ready before start.
    assert [phase for phase, _ in scene.phases] == ['waiting', 'advance']
    assert len(scene.snapshots) == 1


def test_wait_hint_exceeding_remaining_wait_budget_stops_before_sleep(recovery):
    scene = recovery
    scene.policy['max_wait_seconds'] = 8.
    with pytest.raises(controller._AutomaticRecoveryUnavailable, match='automatic_recovery_wait_limit'):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    assert scene.sleeps == [] and scene.launches == []
    assert contracts.read(scene.record / 'automatic-recovery.json')['service_wait_seconds'] == 7.


def test_deadline_expiry_rechecks_arbiter_and_never_grants_launch(recovery, monkeypatch):
    scene = recovery
    monkeypatch.setattr(controller.continuation, 'automatic_decision',
        lambda root, step, *, inventory=None: dict(scene.decision, action='stop', reason='managed_execution_unknown'))
    with pytest.raises(controller._AutomaticRecoveryUnavailable, match='managed_execution_unknown'):
        controller._wait_automatic_recovery(scene.root, 1, scene.decision, inventory=None)
    assert scene.launches == []
    assert contracts.read(scene.record / 'automatic-recovery.json')['limitation'] == 'managed_execution_unknown'


def test_hard_quota_rearbitration_stops_saved_wait_without_new_attempt_or_refund(recovery,monkeypatch):
    scene=recovery
    path,saved=controller._recovery_state(scene.root,1,scene.decision)
    saved.update(local_wait_seconds=1.,service_wait_seconds=8.)
    contracts.write(path,saved)
    scene.now[0]+=3000.  # The original wait has already expired.
    monkeypatch.setattr(controller.continuation,'automatic_decision',
        lambda root,step,*,inventory=None:dict(scene.decision,action='stop',reason='provider_quota_exhausted'))
    with pytest.raises(controller._AutomaticRecoveryUnavailable,match='provider_quota_exhausted'):
        controller._wait_automatic_recovery(scene.root,1,scene.decision,inventory=None)
    after=contracts.read(path)
    assert scene.launches==[] and scene.sleeps==[]
    assert after['status']=='stopped' and after['limitation']=='provider_quota_exhausted'
    assert after['local_wait_seconds']==1. and after['service_wait_seconds']==8.
    assert after['retry_count']==saved['retry_count'] and after['continue_count']==saved['continue_count']


@pytest.mark.parametrize('role',['H','W','A','E'])
def test_provider_quota_pause_keeps_specific_cause_and_explicit_resume(role):
    failure=dict(category='permanent',codes=['usage_limit_exceeded'],statuses=[429],
        message_patterns=[],message='Original provider hard allowance exhausted.')
    outcome=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event',native_failure=failure)
    ref=dict(path='/instance/native-evidence/002/native-intent.json')
    stopped=controller.continuation.technical_stop_from_facts(dict(step=2,role=role),outcome,
        intent=dict(budget_slice={}),native_intent_ref=ref,recovery_available=True,
        recovery_reason='automatic_recovery_attempt_limit')
    assert stopped['reason']=='provider_quota_exhausted' and stopped['native_failure']==failure
    assert stopped['native_intent_ref']==ref and stopped['expected_attempt']==0
    assert stopped['supported_actions']==['worker-resume'] and stopped['recheck_required'] is True


@pytest.mark.parametrize('entry', ['launch_typed', 'explicit_resume_typed', 'collection_runtime_error'])
def test_native_recovery_consumer_uses_one_original_entry(recovery, monkeypatch, entry):
    scene = recovery
    calls = []

    def first(root, step, *, expected_attempt=None):
        calls.append(('original', step))
        if entry == 'collection_runtime_error':
            raise RuntimeError('Native turn failed before sealing')
        raise controller.continuation.AutomaticRecoveryRequired(scene.decision)

    def collect(root, step, *, _reentry_started=False):
        assert _reentry_started is True
        calls.append(('replacement', step))
        return dict(sealed=True)

    monkeypatch.setattr(controller.continuation, 'automatic_decision',
        lambda root, step, *, inventory: dict(scene.decision))
    monkeypatch.setattr(controller, '_wait_automatic_recovery',
        lambda root, step, decision, *, inventory: scene.launches.append(decision))
    monkeypatch.setattr(controller.native, 'wait_native', collect)
    if entry == 'explicit_resume_typed':
        monkeypatch.setattr(controller.continuation, 'start', first)
        monkeypatch.setattr(controller.budget, 'historical_step_limit', lambda root: 1)
        monkeypatch.setattr(controller, '_run', lambda root: dict(status='finish'))
        assert controller._worker_resume_locked(scene.root, 1) == dict(status='finish')
    else:
        monkeypatch.setattr(controller.native, 'execute_native', first)
        assert controller._native_call(scene.root, 1, launch=entry == 'launch_typed',
            operation=first if entry == 'collection_runtime_error' else None) == dict(sealed=True)
    assert calls == [('original', 1), ('replacement', 1)]
    assert scene.launches == [scene.decision]


@pytest.mark.parametrize('newly_started', [False, True])
def test_collection_startup_receipt_window_never_respawns_an_already_started_recovery(
        recovery, monkeypatch, newly_started):
    """Exercise real polling of unknown -> unstarted -> running -> terminal."""
    scene = recovery
    contracts.write(scene.record / 'native-intent.json', dict(step=1,
        continuation_kind='automatic_recovery', attempt=1))
    states = iter(['unknown', 'unstarted', 'running', 'terminal'])
    starts, collections = [], []
    started = [not newly_started]
    original_start = controller.continuation.automatic_start

    def spawn(root, step, attempt=0):
        starts.append((root, step, attempt))

    def start(root, step, selected, *, inventory=None, recovery_wait):
        original_start(root, step, selected, recovery_wait=recovery_wait)
        controller.runtime.start(root, step, 1)
        started[0] = True

    def execute(root, step):
        raise controller.continuation.AutomaticRecoveryRequired(scene.decision)

    def seal(root, step, *, inventory=None):
        collections.append((root, step))
        return dict(sealed=True)

    monkeypatch.setattr(controller.native, 'time', controller.time)
    monkeypatch.setattr(controller.runtime, 'node_state', lambda root, step, *, inventory=None: next(states))
    monkeypatch.setattr(controller.runtime, 'start', spawn)
    monkeypatch.setattr(controller.native.checkpoint, 'enabled', lambda root, job: False)
    monkeypatch.setattr(controller.continuation, 'automatic_start', start)
    monkeypatch.setattr(controller.continuation, 'automatic_decision', lambda root, step, *, inventory=None:
        dict(action='none') if started[0] else dict(scene.decision))
    monkeypatch.setattr(controller.continuation, 'seal_or_repair', seal)
    monkeypatch.setattr(contracts,'accept_current_inventory',lambda root,step:SimpleNamespace(policy={},native_outcome=None))
    monkeypatch.setattr(controller.native, 'execute_native', execute)
    assert controller._native_call(scene.root, 1, launch=newly_started) == dict(sealed=True)
    assert starts == [(scene.root, 1, 1)]
    assert collections == [(scene.root, 1)]
    assert len(scene.launches) == int(newly_started)


@pytest.mark.parametrize('work_repair', [False, True])
@pytest.mark.parametrize('reason', ['wall_limit', 'token_limit'])
def test_completed_work_uses_verified_partial_exit_at_wait_or_fresh_admission_budget_boundary(
        recovery, monkeypatch, work_repair, reason):
    scene = recovery
    if work_repair:
        scene.decision['work_repair'] = dict(code='worker_delivery_incomplete')
    finished = []

    def execute(root, step):
        raise controller.continuation.AutomaticRecoveryRequired(scene.decision)

    def finish(root, step, selected, stopped, *, inventory=None):
        finished.append((root, step, selected, stopped))
        return dict(sealed=True, partial=True)

    def deny(*args, **kwargs):
        raise budget.NodeBudgetUnavailable(reason)

    monkeypatch.setattr(controller.native, 'execute_native', execute)
    monkeypatch.setattr(controller.native, 'wait_native', lambda *args: pytest.fail('No replacement turn was accepted'))
    monkeypatch.setattr(controller.continuation, 'finish_automatic_work', finish)
    if reason == 'wall_limit':
        scene.limits['seconds_remaining'] = 2.
    else:
        monkeypatch.setattr(controller.continuation, 'automatic_start', deny)
    if work_repair:
        assert controller._native_call(scene.root, 1, launch=True) == dict(sealed=True, partial=True)
        assert finished == [(scene.root, 1, scene.decision, reason)]
    else:
        with pytest.raises(budget.NodeBudgetUnavailable, match=reason):
            controller._native_call(scene.root, 1, launch=True)
        assert finished == []
    saved = contracts.read(scene.record / 'automatic-recovery.json')
    assert saved['status'] == 'stopped' and saved['limitation'] == reason
    assert scene.launches == []


def test_paused_completed_work_never_uses_partial_budget_exit(recovery, monkeypatch):
    scene = recovery
    scene.decision['work_repair'] = dict(code='worker_delivery_incomplete')
    (scene.root / 'pause.request').touch()

    def execute(root, step):
        raise controller.continuation.AutomaticRecoveryRequired(scene.decision)

    monkeypatch.setattr(controller.native, 'execute_native', execute)
    monkeypatch.setattr(controller.continuation, 'finish_automatic_work',
        lambda *args: pytest.fail('Pause does not finish or advance completed work'))
    with pytest.raises(controller._AutomaticRecoveryUnavailable) as caught:
        controller._native_call(scene.root, 1, launch=True)
    assert caught.value.status == 'paused' and scene.launches == []


def test_explicit_resume_preserves_original_integrity_error_despite_recovery_stop(recovery, monkeypatch):
    scene = recovery
    original = ValueError('Original process receipt binding changed')

    def tampered(root, step, *, expected_attempt=None):
        raise original

    monkeypatch.setattr(controller.continuation, 'start', tampered)
    monkeypatch.setattr(controller.budget, 'historical_step_limit', lambda root: 1)
    monkeypatch.setattr(controller.continuation, 'automatic_decision', lambda root, step, *, inventory=None:
        dict(scene.decision, action='stop', reason='automatic_recovery_cleanup_unknown'))
    monkeypatch.setattr(controller, '_run', lambda root: pytest.fail('Integrity failure cannot enter FINAL routing'))
    with pytest.raises(ValueError) as caught:
        controller._worker_resume_locked(scene.root, 1)
    assert caught.value is original
    assert scene.launches == [] and scene.sleeps == []
    assert contracts.read(scene.record / 'automatic-recovery.json')['status'] == 'stopped'


def test_completed_work_total_attempt_cap_retains_verified_partial_exit(recovery,monkeypatch):
    from contextlib import nullcontext
    scene=recovery;inventory=object();job=dict(step=1,role='W')
    decision=dict(action='stop',reason='automatic_recovery_attempt_limit',work_repair={'code':'incomplete'})
    exits=[]
    monkeypatch.setattr(controller.budget,'_operator_writer',lambda root:nullcontext())
    monkeypatch.setattr(controller.continuation,'automatic_decision',lambda root,step,*,inventory:decision)
    monkeypatch.setattr(controller.continuation,'validate_task',lambda root,step,*,inventory:job)
    def finish(root,actual_job,record,reason,*,inventory):
        exits.append((actual_job,reason,inventory))
        return {'sealed':True,'partial':True}
    monkeypatch.setattr(controller.continuation,'_work_exit',finish)
    assert controller.continuation.finish_automatic_work(scene.root,1,decision,
        'automatic_recovery_attempt_limit',inventory=inventory)==dict(sealed=True,partial=True)
    assert exits==[(job,'automatic_recovery_attempt_limit',inventory)]
    with pytest.raises(ValueError,match='exhausted original'):
        controller.continuation.finish_automatic_work(scene.root,1,decision,
            'automatic_recovery_continue_limit',inventory=inventory)


def test_native_integrity_error_cannot_take_an_otherwise_allowed_recovery(recovery, monkeypatch):
    scene = recovery
    original = ValueError('Original process receipt binding changed')

    def tampered(root, step, *, expected_attempt=None):
        raise original

    monkeypatch.setattr(controller.continuation, 'automatic_decision',
        lambda root, step, *, inventory: dict(scene.decision))
    monkeypatch.setattr(controller, '_wait_automatic_recovery',
        lambda *args, **kwargs: pytest.fail('Integrity failure cannot submit a replacement'))
    with pytest.raises(ValueError) as caught:
        controller._native_call(scene.root, 1, operation=tampered)
    assert caught.value is original


def test_exhausted_native_recovery_projects_owner_pause_with_exact_original(recovery, monkeypatch):
    scene=recovery
    job=dict(step=1,role='H')
    outcome=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event')
    contracts.write(scene.record/'native-outcome.json',outcome)
    expected=dict(phase='native_failure',repair_scope='worker_attempt',stage='technical_pause',
        reason='automatic_recovery_attempt_limit',supported_actions=['worker-resume'])
    observed=[]
    def pause(root,settings,completed,last,*,job,record,outcome):
        observed.append((job,record,outcome))
        return dict(status='technical_pause',technical_stop=expected)
    monkeypatch.setattr(controller,'_technical_pause_result',pause)
    result=controller._automatic_pause_result(scene.root,{},0,None,job=job,
        error=controller._AutomaticRecoveryUnavailable('automatic_recovery_attempt_limit'))
    assert result==dict(status='technical_pause',technical_stop=expected)
    assert observed==[(job,scene.record,outcome)]


@pytest.mark.parametrize('role',['H','W','A','E'])
@pytest.mark.parametrize('session_available',[False,True])
def test_failed_ordinary_task_pause_names_explicit_original_resume(role,session_available):
    job=dict(step=2,role=role)
    intent=dict(budget_slice={})
    outcome=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event')
    ref=dict(path='/instance/native-evidence/002/continuations/003/native-intent.json')
    stopped=controller.continuation.technical_stop_from_facts(job,outcome,intent=intent,
        native_intent_ref=ref,attempt=3,recovery_available=True,
        recovery_reason='automatic_recovery_attempt_limit',session_available=session_available)
    assert stopped['phase']=='native_failure' and stopped['stage']=='technical_pause'
    assert stopped['expected_attempt']==3 and stopped['native_intent_ref']==ref
    assert stopped['after_interrupt'] is True
    assert stopped['new_context'] is not session_available
    assert stopped['session_available'] is session_available
    assert stopped['supported_actions']==['worker-resume']
    assert stopped['reason']=='automatic_recovery_attempt_limit'


@pytest.mark.parametrize('change',['missing_outcome','unknown_cleanup','unknown_submission',
    'completed','final','formal_review','repair','closeout','direct_author','recovered_author'])
def test_failed_native_pause_keeps_exact_scope_and_requires_stopped_writer_facts(change):
    job=dict(step=2,role='H');intent=dict(budget_slice={})
    outcome=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event')
    if change=='missing_outcome':outcome={}
    if change=='unknown_cleanup':outcome['cleanup']='unknown'
    if change=='unknown_submission':outcome['native_started']=None
    if change=='completed':outcome['terminal_observed']=True
    if change=='final':job['final_only']=True
    if change=='formal_review':job['formal_review']={'subject':1}
    if change=='repair':intent['output_repair']={'source_attempt':0}
    if change=='closeout':job['purpose']='closeout'
    if change=='direct_author':intent['continuation_kind']='author_closeout'
    if change=='recovered_author':
        intent.update(continuation_kind='reentry',author_closeout={'path':'exact-author-permit'})
    ref={'path':'/instance/original'}
    stopped=controller.continuation.technical_stop_from_facts(job,outcome,intent=intent,
        native_intent_ref=ref,recovery_available=True)
    if change in {'missing_outcome','unknown_cleanup','unknown_submission','completed'}:
        assert stopped is None
    else:
        # This projection consumes owner admission; scope kind never creates
        # another permission gate or rewrites the exact stopped source.
        assert stopped['pending_step']==job['step'] and stopped['pending_role']==job['role']
        assert stopped['native_intent_ref']==ref and stopped['recovery_available'] is True
        assert stopped['after_interrupt'] is True and stopped['new_context'] is True
        assert stopped['supported_actions']==['worker-resume']


def test_failed_native_saved_projection_remains_recheck_only(recovery):
    scene=recovery
    contracts.write(scene.record/'native-intent.json',dict(step=1,attempt=0,
        task_ref=contracts.record_ref(scene.root/'jobs/001.json'),budget_slice={}))
    contracts.write(scene.record/'native-outcome.json',dict(native_started=True,
        terminal_observed=False,returncode=1,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event'))
    path,saved=controller._recovery_state(scene.root,1,scene.decision)
    contracts.write(path,dict(saved,status='stopped',limitation='automatic_recovery_attempt_limit'))
    node=ui_saved_status._node(scene.root,1,dict(step=1,role='H'))
    stopped=node['technical_stop']
    assert stopped['phase']=='native_failure'
    assert stopped['reason']=='automatic_recovery_attempt_limit'
    assert stopped['native_intent_ref']==contracts.record_ref(scene.record/'native-intent.json')
    assert stopped['supported_actions']==[] and stopped['recovery_available'] is False
    assert node['state']=='automatic_recovery_stopped'


@pytest.mark.parametrize('blocked',['managed_execution','process_identity','session','budget',None])
def test_native_failure_owner_rechecks_current_original_before_offering_resume(recovery,monkeypatch,blocked):
    from scidiscovery.research_loop import accepted_budget, backends, execution_recovery, profiles
    scene=recovery;job=dict(step=1,role='H');intent=dict(budget_slice={})
    outcome=dict(native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event')
    class Head(dict):
        base={}
        @property
        def current_job(self):return self['current_job']
        def row(self, key):return dict(step=1,intent=contracts.read(scene.record/'native-intent.json'),status='closed') if key.startswith('attempt/') else None
    head=Head(current_job=dict(step=1,job_ref=contracts.record_ref(scene.root/'jobs/001.json')),
        closeout=None,final_return=None,active_audit=None,unresolved_actions=[],
        delivery_preparation=dict(unresolved_ref=None))
    def proof(*args,**kwargs):
        if blocked=='process_identity':
            raise controller.continuation.ResumeUnavailable('unexpected_recovery_original_process_identity_invalid')
        return dict(status='stopped')
    def session(*args,**kwargs):
        if blocked=='session':
            raise controller.continuation.ResumeUnavailable('worker_resume_metadata_unavailable')
        return {'thread_id':'original'}
    monkeypatch.setattr(accepted_budget,'read',lambda root:head)
    monkeypatch.setattr(accepted_budget,'usage',lambda root,*,head:dict(accounted_tokens=2))
    monkeypatch.setattr(contracts,'settings_for_job',lambda root,job,**kwargs:
        dict(resume_policy=dict(max_attempts=2)))
    monkeypatch.setattr(controller.execution,'accepted_attempts_from_facts',
        lambda *args,**kwargs:[(scene.record,dict(step=1,intent=intent,status='closed'))])
    monkeypatch.setattr(controller.budget,'execution_blocked',lambda root:False)
    monkeypatch.setattr(execution_recovery,'pending',lambda root:blocked=='managed_execution')
    monkeypatch.setattr(controller.correction,'gate',lambda *args:None)
    monkeypatch.setattr(controller.continuation,'_native_writer_facts',lambda *args:outcome)
    monkeypatch.setattr(controller.continuation,'_owner_interruption_proof',proof)
    monkeypatch.setattr(controller.continuation,'validate_launcher',lambda *args:None)
    monkeypatch.setattr(controller.continuation,'_automatic_session_from_facts',session)
    monkeypatch.setattr(controller.execution,'identity',lambda *args:{'task':'exact'})
    monkeypatch.setattr(profiles,'validate_intent',lambda *args:None)
    backend=SimpleNamespace(supports_resume=True)
    monkeypatch.setattr(backends,'selected',lambda policy:SimpleNamespace(for_job=lambda job:backend))
    monkeypatch.setattr(controller.budget,'snapshot',lambda root:dict(max_tokens=100,
        seconds_remaining=0. if blocked=='budget' else 30.))
    stopped=controller.continuation.technical_stop(scene.root,job,scene.record,outcome)
    available=blocked in {None,'managed_execution','session'}
    assert stopped['recovery_available'] is available
    assert stopped['supported_actions']==(['worker-resume'] if available else [])
    assert stopped['native_intent_ref']==contracts.record_ref(scene.record/'native-intent.json')
    session_available=blocked not in {'session','process_identity'}
    assert stopped['session_available'] is session_available
    assert stopped['new_context'] is not session_available
    if blocked=='process_identity':
        assert stopped['blocked_reason']=='unexpected_recovery_original_process_identity_invalid'
    elif blocked=='budget':
        assert stopped['blocked_reason']=='worker_resume_budget_unavailable'


def test_saved_node_projection_omits_private_recovery_bindings(recovery):
    scene = recovery
    path, saved = controller._recovery_state(scene.root, 1, scene.decision)
    contracts.write(path, dict(saved, status='waiting'))
    contracts.write(scene.record / 'native-outcome.json', dict(returncode=1, stop_reason='native_failure_event'))
    shown = ui_saved_status._node(scene.root, 1, dict(role='H'))
    assert shown['state'] == 'automatic_recovery_waiting'
    assert shown['automatic_recovery']['retry_count'] == 1
    assert 'source_intent_ref' not in shown['automatic_recovery']
    assert 'task_ref' not in shown['automatic_recovery']


def test_saved_active_attempt_shows_accepted_recovery_counts(recovery, monkeypatch):
    scene = recovery
    attempt = scene.record / 'continuations/001'
    contracts.write(attempt / 'native-intent.json', dict(automatic_recovery=dict(action='continue',
        reason='native_incomplete', wait_seconds=3., counters=dict(retries=2, continues=1, wait_seconds=7.))))
    contracts.write(attempt / 'runner-process.json', dict(task_ref='fixture'))
    monkeypatch.setattr(ui_saved_status.runtime, 'process_live', lambda *args: True)
    shown = ui_saved_status._node(scene.root, 1, dict(role='H'))
    assert shown['state'] == 'running'
    assert shown['automatic_recovery']['retry_count'] == 2
    assert shown['automatic_recovery']['continue_count'] == 2
    assert shown['automatic_recovery']['service_wait_seconds'] == 10.


@pytest.mark.parametrize('automatic, category, allowed', [(False, 'temporary', False),
    (True, 'temporary', True), (True, 'incomplete', True), (True, 'permanent', True),
    (True, 'unknown', True)])
def test_missing_usage_is_only_a_lower_bound_for_verified_recoverable_source(tmp_path, monkeypatch, automatic, category, allowed):
    root = tmp_path / 'instance'
    record = root / 'native-evidence/001'
    job = dict(step=1, role='H')
    policy = dict(max_observed_tokens=100, max_seconds=30.)
    contracts.write(root / 'jobs/001.json', job)
    contracts.write(record / 'native-intent.json', dict(step=1,
        task_ref=contracts.record_ref(root / 'jobs/001.json'), budget_slice=dict(role='H', limits=policy)))
    outcome = dict(terminal_observed=False, stop_reason='native_failure_event',
        cleanup='observed_group_cleaned', native_failure=dict(category=category),
        budget_slice=dict(role='H', limits=policy, usage_observed=False, dispatches=1,
            input_tokens=0, cached_input_tokens=0, output_tokens=0, observed_tokens=0, advance_seconds=2.))
    contracts.write(record / 'native-outcome.json', outcome)
    monkeypatch.setattr(budget, 'node_limits', lambda root, job, *, settings=None: policy)
    monkeypatch.setattr(budget.contracts, 'settings', lambda root, job=None: {})
    monkeypatch.setattr(budget, 'native_completion_known', lambda outcome, settings=None, **kwargs: False)
    monkeypatch.setattr(controller.continuation, '_automatic_source_from_facts', lambda record, *, policy, intent, outcome, job=None: outcome)
    keyword = dict(automatic_recovery=dict(action='retry')) if automatic else {}
    if allowed:
        assert budget._attempt_consumption(root, job, [record], **keyword) == (0, 2.)
    else:
        with pytest.raises(ValueError, match='Missing billing'):
            budget._attempt_consumption(root, job, [record], **keyword)
    assert not (record / 'usage.json').exists()


@pytest.fixture
def accepted_without_source_usage(tmp_path, monkeypatch):
    """Accepted source and successor facts for the runner's budget recheck."""
    root = tmp_path / 'instance'
    source = root / 'native-evidence/001'
    current = source / 'continuations/001'
    job = dict(step=1, role='H')
    policy = dict(max_observed_tokens=100, max_seconds=30.)
    limits = dict(max_tokens=1000, max_seconds=100., advance_seconds=11.)
    contracts.write(root / 'jobs/001.json', job)
    task_ref = contracts.record_ref(root / 'jobs/001.json')
    contracts.write(source / 'native-intent.json', dict(step=1, task_ref=task_ref,
        budget_slice=dict(role='H', limits=policy)))
    outcome = dict(terminal_observed=False, stop_reason='native_failure_event',
        cleanup='observed_group_cleaned', native_failure=dict(category='temporary'),
        budget_slice=dict(role='H', limits=policy, usage_observed=False, dispatches=1,
            input_tokens=0, cached_input_tokens=0, output_tokens=0, observed_tokens=0, advance_seconds=2.))
    contracts.write(source / 'native-outcome.json', outcome)
    intent = dict(step=1, attempt=1, task_ref=task_ref, continuation_kind='automatic_recovery',
        budget_slice=dict(task_ref=task_ref, role='H', limits=policy,
            shared_limits=dict(max_tokens=1000, max_seconds=100.), advance_seconds=10.,
            previous_tokens=0, previous_seconds=2.))
    contracts.write(current / 'native-intent.json', intent)
    monkeypatch.setattr(budget, 'node_limits', lambda root, job, *, settings=None: policy)
    monkeypatch.setattr(budget.contracts, 'settings', lambda root, job=None: {})
    monkeypatch.setattr(budget, 'native_completion_known', lambda outcome, settings=None, **kwargs: False)
    monkeypatch.setattr(controller.continuation, '_automatic_source_from_facts', lambda record, *, policy, intent, outcome, job=None: outcome)
    monkeypatch.setattr(budget, 'node_mode', lambda root: 'soft')
    # Lifecycle/source validation owns the records reader. This fixture tests
    # the budget's exact accepted-intent and prior-slice consumption boundary.
    monkeypatch.setattr(controller.execution, 'records', lambda root, step, *, inventory=None: [source, current])
    return SimpleNamespace(root=root, source=source, current=current, job=job,
        intent=intent, outcome=outcome, limits=limits)


@pytest.mark.parametrize('kind, category, allowed', [
    ('automatic_recovery', 'temporary', True), ('automatic_recovery', 'incomplete', True),
    ('repair', 'temporary', False), ('reentry', 'temporary', False),
    ('automatic_recovery', 'permanent', True), ('automatic_recovery', 'unknown', True)])
def test_runner_budget_recheck_retains_exact_automatic_successor_for_missing_source_usage(
        accepted_without_source_usage, kind, category, allowed):
    scene = accepted_without_source_usage
    scene.intent['continuation_kind'] = kind
    scene.outcome['native_failure']['category'] = category
    contracts.write(scene.current / 'native-intent.json', scene.intent)
    contracts.write(scene.source / 'native-outcome.json', scene.outcome)
    if allowed:
        assert budget._node_duration(scene.root, scene.job, scene.intent, scene.limits) == 3.
        assert budget.stop_node(scene.root, scene.job, scene.intent, scene.limits, {}) is None
    else:
        with pytest.raises(ValueError, match='Missing billing'):
            budget._node_duration(scene.root, scene.job, scene.intent, scene.limits)
    assert not (scene.source / 'usage.json').exists()


def test_runner_budget_recheck_cannot_refund_unmetered_source_duration(accepted_without_source_usage):
    scene = accepted_without_source_usage
    scene.intent['budget_slice']['previous_seconds'] = 0.
    contracts.write(scene.current / 'native-intent.json', scene.intent)
    with pytest.raises(ValueError, match='cannot refund'):
        budget._node_duration(scene.root, scene.job, scene.intent, scene.limits)
    assert not (scene.source / 'usage.json').exists()


def test_runner_budget_recheck_rejects_changed_automatic_successor(accepted_without_source_usage):
    scene = accepted_without_source_usage
    supplied = dict(scene.intent, automatic_recovery=dict(action='retry', source_attempt=9))
    with pytest.raises(ValueError, match='exact accepted intent'):
        budget._node_duration(scene.root, scene.job, supplied, scene.limits)


def test_waiting_recovery_remains_visible_in_existing_role_facts():
    saved = dict(status='waiting', reason='temporary_capacity',
        next_attempt_at='2026-10-26T00:01:00+00:00', retry_count=2,
        continue_count=1, service_wait_seconds=30., limitation='Unknown calls are never resubmitted')
    node = dict(step=3, role='W', state='automatic_recovery_waiting', automatic_recovery=saved)
    line = ui_view.role_line(None, node, lambda text, limit=0: text)
    shown = ' '.join(item['value'] for item in line['facts'])
    assert 'temporary_capacity' in shown and saved['next_attempt_at'] in shown


def test_service_recovery_headline_does_not_claim_scientific_failure():
    node = dict(step=1, role='H', state='automatic_recovery_waiting',
        automatic_recovery=dict(status='waiting', reason='temporary_service', next_attempt_at='2026-10-26T00:01:00Z'))
    presentation = dict(current=node, completed=False, waiting=False, active=False, state=node['state'])
    value = ui_view.status_summary(presentation, {}, clean=lambda text, limit: text)
    assert value['state'] == 'service_wait'
    assert 'temporary_service' in value['headline']
    assert ui_view.status_summary(presentation, dict(paused=True))['state'] == 'paused'


@pytest.mark.parametrize('action', ['retry', 'continue', 'stop'])
def test_incomplete_native_turn_error_arbitrates_recovery_unlike_integrity_value_error(recovery, monkeypatch, action):
    scene = recovery
    outcome = dict(native_started=True, terminal_observed=False, returncode=1,
        stop_reason='native_failure_event', cleanup='observed_group_cleaned')
    inventory = contracts.CurrentInventory(scene.root, dict(step=1, role='H'), scene.record, 0,
        [], {}, native_outcome=outcome)
    decisions = []
    waits = []
    calls = []

    def fail_incomplete(root, step):
        calls.append(('incomplete', step))
        raise contracts.IncompleteNativeTurnError('Terminal scientific output is unverified or changed',
            inventory=inventory, record=scene.record, outcome=outcome)

    def collect(root, step, *, _reentry_started=False):
        assert _reentry_started is True
        calls.append(('collect', step))
        return dict(sealed=True)

    def decide(root, step, *, inventory=None):
        decisions.append(inventory)
        return dict(scene.decision, action=action,
            reason='automatic_recovery_attempt_limit' if action == 'stop' else 'temporary_capacity')

    monkeypatch.setattr(controller.continuation, 'automatic_decision', decide)
    monkeypatch.setattr(controller, '_wait_automatic_recovery',
        lambda root, step, decision, *, inventory=None: waits.append((decision['action'], inventory)))
    monkeypatch.setattr(controller.native, 'wait_native', collect)
    if action == 'stop':
        with pytest.raises(controller._AutomaticRecoveryUnavailable) as caught:
            controller._native_call(scene.root, 1, operation=fail_incomplete)
        assert caught.value.status == 'automatic_recovery_stopped'
        assert caught.value.inventory is inventory
        assert str(caught.value) == 'automatic_recovery_attempt_limit'
        assert contracts.read(scene.record / 'automatic-recovery.json')['status'] == 'stopped'
        assert waits == []
        assert calls == [('incomplete', 1)]
    else:
        assert controller._native_call(scene.root, 1, operation=fail_incomplete) == dict(sealed=True)
        assert waits == [(action, inventory)]
        assert calls == [('incomplete', 1), ('collect', 1)]
    assert decisions == [inventory]

    integrity = ValueError('Terminal scientific output is unverified or changed')

    def fail_integrity(root, step):
        raise integrity

    waits.clear()
    decisions.clear()
    (scene.record / 'automatic-recovery.json').unlink(missing_ok=True)
    with pytest.raises(ValueError) as caught_integrity:
        controller._native_call(scene.root, 1, operation=fail_integrity)
    assert caught_integrity.value is integrity
    assert waits == []
    assert decisions == [None]
    if action == 'stop':
        assert contracts.read(scene.record / 'automatic-recovery.json')['status'] == 'stopped'


def test_automatic_pause_result_attributes_latest_attempt_without_reopening_outcome(tmp_path, monkeypatch):
    root = tmp_path / 'instance'
    attempt_0 = root / 'native-evidence/001'
    attempt_1 = attempt_0 / 'continuations/001'
    job = dict(step=1, role='W')
    contracts.write(root / 'jobs/001.json', job)
    contracts.write(attempt_0 / 'native-outcome.json', dict(
        native_started=True, terminal_observed=True, returncode=0,
        stop_reason=None, cleanup='observed_group_cleaned'))
    outcome_rc1 = dict(native_started=True, terminal_observed=False, returncode=1,
        stop_reason='native_failure_event', cleanup='observed_group_cleaned')
    inventory = contracts.CurrentInventory(root, job, attempt_1, 1, [], {}, native_outcome=outcome_rc1)
    error = controller._AutomaticRecoveryUnavailable('automatic_recovery_attempt_limit', inventory=inventory)
    observed = []

    monkeypatch.setattr(controller.execution, 'record',
        lambda *args, **kwargs: pytest.fail('Must reuse error.inventory.record without calling execution.record'))
    monkeypatch.setattr(contracts, 'native_outcome',
        lambda *args, **kwargs: pytest.fail('Must reuse error.inventory.native_outcome without reopening disk'))
    monkeypatch.setattr(controller, '_technical_pause_result',
        lambda r, settings, completed, last, *, job, record, outcome:
            observed.append((job, record, outcome)) or dict(
                status='technical_pause', pending_step=job['step'], attempt=1, record=str(record)))

    result = controller._automatic_pause_result(root, {}, 0, None, job=job, error=error)
    assert result == dict(status='technical_pause', pending_step=1, attempt=1, record=str(attempt_1))
    assert observed == [(job, attempt_1, outcome_rc1)]


@pytest.mark.parametrize('branch', ['launch', 'recovery'])
@pytest.mark.parametrize('arbitration', ['none', 'stop'])
def test_run_attributes_incomplete_continuation_to_latest_attempt_despite_attempt0_rc0(
        tmp_path, monkeypatch, branch, arbitration):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Retain latest failed continuation attribution.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=100., max_steps=3, model='fixture',
        reasoning_effort='high', search_policy=None)
    attempt_0 = root / 'native-evidence/001'
    attempt_1 = attempt_0 / 'continuations/001'
    if branch == 'recovery':
        contracts.build_job(root, 1, 'W', [])
        contracts.write(attempt_0 / 'native-intent.json', dict(step=1,
            task_ref=contracts.record_ref(root / 'jobs/001.json'), budget_slice={}))
    outcome_rc0 = dict(native_started=True, terminal_observed=True, returncode=0,
        stop_reason=None, cleanup='observed_group_cleaned')
    outcome_rc1 = dict(native_started=True, terminal_observed=False, returncode=1,
        stop_reason='native_failure_event', cleanup='observed_group_cleaned')

    def fail_latest(actual_root, step):
        contracts.write(attempt_0 / 'native-intent.json', dict(step=step,
            task_ref=contracts.record_ref(actual_root / 'jobs/001.json'), budget_slice={}))
        contracts.write(attempt_0 / 'native-outcome.json', outcome_rc0)
        contracts.write(attempt_1 / 'native-intent.json', dict(step=step, attempt=1,
            task_ref=contracts.record_ref(actual_root / 'jobs/001.json'), budget_slice={}))
        actual_job = contracts.read(actual_root / 'jobs/001.json')
        inventory = contracts.CurrentInventory(actual_root, actual_job, attempt_1, 1,
            [], {}, native_outcome=outcome_rc1)
        raise contracts.IncompleteNativeTurnError('Terminal scientific output is unverified or changed',
            inventory=inventory, record=attempt_1, outcome=outcome_rc1)

    if branch == 'launch':
        monkeypatch.setattr(controller.native, 'execute_native', fail_latest)
    else:
        monkeypatch.setattr(controller.runtime, 'node_state', lambda actual_root, step: 'terminal')
        monkeypatch.setattr(controller.native, 'wait_native', fail_latest)

    monkeypatch.setattr(controller.continuation, 'automatic_decision', lambda actual_root, step, *, inventory=None:
        dict(action='stop', reason='automatic_recovery_attempt_limit', source_record=str(attempt_1),
            source_attempt=1, counters=dict(continues=0, retries=1, wait_seconds=0.))
        if arbitration == 'stop' else dict(action='none'))
    if arbitration == 'stop':
        monkeypatch.setattr(controller.execution, 'record',
            lambda actual_root, step, *args, **kwargs: attempt_1)
    else:
        monkeypatch.setattr(controller, '_terminal_success',
            lambda *args: pytest.fail('IncompleteNativeTurnError must not probe _terminal_success or attempt 0'))
    monkeypatch.setattr(contracts, 'native_outcome',
        lambda *args, **kwargs: pytest.fail('Must not reopen disk native-outcome.json when outcome is supplied'))

    observed = []

    def fake_stop_facts(actual_root, actual_job, record, outcome):
        observed.append((actual_job['step'], record, outcome))
        return dict(phase='native_failure', stage='technical_pause', pending_step=actual_job['step'],
            pending_role=actual_job['role'], reason='automatic_recovery_attempt_limit',
            repair_scope='worker_attempt', recovery_available=True, recheck_required=True,
            expected_attempt=1, supported_actions=['worker-resume']), {}

    monkeypatch.setattr(controller.continuation, 'technical_stop_facts', fake_stop_facts)
    with controller._writer(root):
        result = controller._run(root)
    assert result['status'] == 'technical_pause'
    assert result['pending_step'] == 1
    assert result['technical_stop']['expected_attempt'] == 1
    assert observed == [(1, attempt_1, outcome_rc1)]


def test_run_unsealed_launch_fallback_attributes_latest_attempt(tmp_path, monkeypatch):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Retain latest unsealed continuation attribution.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=100., max_steps=3, model='fixture',
        reasoning_effort='high', search_policy=None)
    attempt_0 = root / 'native-evidence/001'
    attempt_1 = attempt_0 / 'continuations/001'
    outcome_rc0 = dict(native_started=True, terminal_observed=True, returncode=0,
        stop_reason=None, cleanup='observed_group_cleaned')
    outcome_rc1 = dict(native_started=True, terminal_observed=False, returncode=1,
        stop_reason='native_failure_event', cleanup='observed_group_cleaned')

    def return_unsealed(actual_root, step, *, launch=False):
        assert launch is True
        contracts.write(attempt_0 / 'native-intent.json', dict(step=step,
            task_ref=contracts.record_ref(actual_root / 'jobs/001.json'), budget_slice={}))
        contracts.write(attempt_0 / 'native-outcome.json', outcome_rc0)
        contracts.write(attempt_1 / 'native-intent.json', dict(step=step, attempt=1,
            task_ref=contracts.record_ref(actual_root / 'jobs/001.json'), budget_slice={}))
        contracts.write(attempt_1 / 'native-outcome.json', outcome_rc1)

    monkeypatch.setattr(controller, '_native_call', return_unsealed)
    monkeypatch.setattr(controller.execution, 'record', lambda actual_root, step, *args, **kwargs: attempt_1)
    observed = []

    def fake_stop_facts(actual_root, actual_job, record, outcome):
        observed.append((actual_job['step'], record, outcome))
        return dict(phase='native_failure', stage='technical_pause', pending_step=actual_job['step'],
            pending_role=actual_job['role'], reason='native_failure',
            repair_scope='worker_attempt', recovery_available=True, recheck_required=True,
            expected_attempt=1, supported_actions=['worker-resume']), {}

    monkeypatch.setattr(controller.continuation, 'technical_stop_facts', fake_stop_facts)
    with controller._writer(root):
        result = controller._run(root)
    assert result['status'] == 'technical_pause'
    assert result['technical_stop']['expected_attempt'] == 1
    assert observed == [(1, attempt_1, outcome_rc1)]


@pytest.mark.parametrize('successor', [False, True])
def test_worker_closeout_passes_native_call_wait_fn_to_author_closeout(tmp_path, monkeypatch, successor):
    from contextlib import nullcontext
    from scidiscovery.research_loop import author_closeout

    root = tmp_path / 'instance'
    root.mkdir()
    seen = []
    monkeypatch.setattr(controller, '_writer', lambda actual_root: nullcontext())
    monkeypatch.setattr(controller, '_inactive_on_error', lambda actual_root, reason: nullcontext())
    monkeypatch.setattr(controller.budget, 'closeout_state', lambda actual_root: dict(begin=None))
    monkeypatch.setattr(controller.budget, 'historical_step_limit', lambda actual_root: 2)
    monkeypatch.setattr(controller.execution, 'records', lambda actual_root, step: [root / 'native-evidence/001'])
    monkeypatch.setattr(controller, '_start_closeout', lambda actual_root, cutoff, first, reason:
        dict(status='closeout_started', cutoff=cutoff, first=first, reason=reason))
    monkeypatch.setattr(author_closeout, 'start',
        lambda actual_root, step, **kwargs: seen.append(('start', actual_root, step, kwargs)))
    monkeypatch.setattr(author_closeout, 'start_successor',
        lambda actual_root, step, **kwargs: seen.append(('start_successor', actual_root, step, kwargs)))

    if successor:
        result = controller.worker_closeout(root, 1, max_tokens=500, max_seconds=30.,
            authorization_note='continue closeout', successor=True, authorization_statement='second turn')
        assert result == dict(status='closeout_started', cutoff=1, first=2, reason='operator_author_closeout_successor')
        assert seen == [('start_successor', root.resolve(), 1, dict(
            max_tokens=500, max_seconds=30., authorization_note='continue closeout',
            authorization_statement='second turn', wait_fn=controller._native_call))]
    else:
        result = controller.worker_closeout(root, 1, max_tokens=500, max_seconds=30.,
            authorization_note='begin closeout')
        assert result == dict(status='closeout_started', cutoff=1, first=2, reason='operator_author_closeout')
        assert seen == [('start', root.resolve(), 1, dict(
            max_tokens=500, max_seconds=30., authorization_note='begin closeout',
            wait_fn=controller._native_call))]


@pytest.mark.parametrize('window,known,starts',[(5.,True,True),(2.,True,False),(5.,False,False)])
def test_protected_final_backoff_uses_original_finite_window(recovery,monkeypatch,window,known,starts):
    scene=recovery
    scene.limits.update(seconds_remaining=0.,wall_deadline_bounded=True)
    settings=dict(resume_policy=dict(automatic_recovery=scene.policy),
        wall_deadline=dict(boot_id='fixture-boot',at_boottime=90.))
    job=dict(step=1,role='A',final_only=True,task_view_version=contracts.TASK_VIEW_VERSION)
    contracts.write(scene.root/'jobs/001.json',job)
    event=dict(kind='final_a_return',step=1,seq=1,boot_id='fixture-boot',at_boottime=100.,
        anchor=dict(limits=dict(max_seconds=window)))
    path=scene.root/'control-ledger/000001.json';contracts.write(path,event)
    marker=dict(seq=1,record=contracts.record_ref(path))
    intent=dict(step=1,budget_slice=dict(final_return=marker))
    contracts.write(scene.record/'native-intent.json',intent)
    monkeypatch.setattr(controller.configuration_updates,'for_step',lambda *_:settings)
    monkeypatch.setattr(budget,'final_a_return',lambda *args:event)
    monkeypatch.setattr(controller.continuation,'known_recovery_stop',lambda *args,**kwargs:known)
    inventory=contracts.CurrentInventory(scene.root,job,scene.record,0,[],{},
        policy=settings,native_intent=intent,native_outcome={})
    if starts:
        controller._wait_automatic_recovery(scene.root,1,scene.decision,inventory=inventory)
        assert scene.sleeps==[1.,1.,1.] and len(scene.launches)==1
    else:
        with pytest.raises(budget.NodeBudgetUnavailable,match='worker_resume_node_exhausted' if known else 'wall_limit'):
            controller._wait_automatic_recovery(scene.root,1,scene.decision,inventory=inventory)
        assert not scene.launches and scene.sleeps==([1.,1.] if known else [])


@pytest.mark.parametrize('reason',['managed_execution_status_unknown','managed_execution_terminal_wake_deadline'])
def test_legacy_incomplete_ending_preserves_reason_at_wall(tmp_path,monkeypatch,reason):
    from scidiscovery.research_loop import managed_wait
    root=tmp_path/'instance'
    ending=dict(reason=reason)
    path=root/'native-evidence/001/stage-end.json'
    contracts.write(path,ending)
    original=path.read_bytes()
    inventory=SimpleNamespace(stage_end=ending,policy=dict(wall_deadline={'at_boottime':1.}))
    monkeypatch.setattr(budget,'snapshot',lambda *_:dict(seconds_remaining=0.))
    with pytest.raises(budget.NodeBudgetUnavailable,match='wall_limit'):
        managed_wait.check_ended_admission(root,inventory)
    (root/'pause.request').touch()
    with pytest.raises(managed_wait.ExecutionWaiting,match='paused_'):
        managed_wait.check_ended_admission(root,inventory)
    assert path.read_bytes()==original and 'work_exit' not in inventory.stage_end


@pytest.mark.parametrize('version', [None, 2])
@pytest.mark.parametrize('with_inventory', [False, True])
def test_old_task_backoff_refused_before_recovery_record_or_budget_transition(recovery, version, with_inventory):
    scene=recovery
    job=contracts.read(scene.root/'jobs/001.json')
    if version is None:job.pop('task_view_version')
    else:job['task_view_version']=version
    contracts.write(scene.root/'jobs/001.json',job)
    before=(scene.root/'jobs/001.json').read_bytes()
    inventory=SimpleNamespace(job=job) if with_inventory else None
    with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
        controller._wait_automatic_recovery(scene.root,1,scene.decision,inventory=inventory)
    assert not (scene.record/'automatic-recovery.json').exists()
    assert scene.phases==scene.sleeps==scene.launches==[]
    assert before==(scene.root/'jobs/001.json').read_bytes()
