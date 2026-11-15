"""An unknown managed experiment call is a retained fact, not a control block."""
import copy

import pytest

from scidiscovery.research_loop import accepted_budget as accepted, accepted_search, budget
from scidiscovery.research_loop import candidate_audit, controller, correction, delivery, execution_recovery
from test_accepted_budget_head import prepare
from test_candidate_audit import audit_fixture, _closeout_audit_request
from test_correction import scene, supplied_pause  # noqa: F401  (pytest fixtures)
from test_delivery import prepare_fixture, closeout_decision, accepted as accepted_action

REAL_EXECUTION_BLOCKED = budget.execution_blocked


def accept_unknown_call(root, step=1, call_id='original', *, node=False):
    """Accept one original search/call fact whose outcome stays unknown."""
    head = accepted.read(root)
    summary = copy.deepcopy(head['search'])
    call = dict(step=step, source_step=step, call_id=call_id, status='unknown', mechanism_binding=None,
        origin_identity=head.prefix['branch'], observation_ref=dict(path='original-observation.json'),
        call_index=0, recovery_ref=None)
    rows = {accepted_search.key('call', f'{step}:{call_id}'): call}
    if node:  # A W node retaining this pending original, as a recovery requires.
        rows[accepted_search.key('node', step)] = dict(step=step, role='W', pending_executions=None,
            pending_calls=[dict(call_id=call_id, recovery_ref=None)], pending_namespace_unavailable=False,
            origin_identity=head.prefix['branch'])
    summary['current_facts'].update(rows)
    with budget._ledger_writer(root):
        accepted.append(root, head, kind='execution_recovery', updates=dict(search=summary), rows=rows)
    assert execution_recovery.pending(root) and not execution_recovery.pending(root, live_only=True)
    return call


def confirmed(binding):
    def invoke(root, intent, *args, **kwargs):
        return dict(status='confirmed', operation_id=binding['operation_id'], candidate_id=binding['candidate_id'],
            artifact_ref=binding['source']['objects']['artifact'], note='Same exact target verified',
            cleanup_confirmed=True)
    return invoke


def test_unknown_call_leaves_clock_and_amendment_open_while_live_call_still_waits(tmp_path):
    root = prepare(tmp_path)
    accept_unknown_call(root, node=True)
    assert not budget.execution_blocked(root)
    budget.inactive(root, 'query_finished')
    assert budget.snapshot(root)['clock_phase'] == 'paused'
    assert budget.amend(root, max_tokens=2000, authorization_note='External operator')['consumption'] == 'retained'
    # A verifiably live native state for the same original keeps today's wait.
    head = accepted.read(root)
    running = dict(version=2, source_step=1, call_id='original', phase='status',
        row=dict(call_id='original', status='unknown'), native_state='running')
    execution_recovery._publish_fact(root, head, 1, 'original',
        dict(path=f'{execution_recovery.DIRECTORY}/001/original/000001.json'), running)
    assert execution_recovery.pending(root, live_only=True) and budget.execution_blocked(root)
    budget.inactive(root, 'query_finished')
    assert budget.snapshot(root)['clock_phase'] == 'waiting'
    with pytest.raises(RuntimeError, match='running or unknown original'):
        budget.amend(root, max_tokens=3000, authorization_note='External operator')


def test_unknown_call_does_not_refuse_correction_acknowledgment(supplied_pause, monkeypatch):
    root, trigger, state = supplied_pause
    monkeypatch.setattr(budget, 'execution_blocked', REAL_EXECUTION_BLOCKED)
    accept_unknown_call(root)
    with controller._writer(root):
        receipt = correction.acknowledge(root, trigger['trigger_id'], 'Operator decision')
    assert receipt['trigger_id'] == trigger['trigger_id']


def test_unknown_call_does_not_block_delivery_but_unresolved_submit_still_does(tmp_path, monkeypatch):
    root, _, nodes = prepare_fixture(tmp_path)
    refs = delivery.freeze_sources(root, nodes)
    _, _, binding = closeout_decision(root, refs)
    accept_unknown_call(root)
    submit = accepted_action(root, binding)
    assert submit['action_kind'] == 'submit'
    # The accepted submit has no outcome: never resubmit it.
    with pytest.raises(budget.DeliveryBlocked, match='unresolved execution'):
        accepted_action(root, binding)
    assert len(budget.closeout_state(root)['actions']) == 1


def test_unknown_call_lets_closeout_deliver(tmp_path, monkeypatch):
    root, _, nodes = prepare_fixture(tmp_path)
    refs = delivery.freeze_sources(root, nodes)
    _, _, binding = closeout_decision(root, refs)
    accept_unknown_call(root)
    monkeypatch.setattr(delivery, 'invoke', confirmed(binding))
    result = controller.closeout(root)
    assert result['status'] == 'delivery_confirmed'
    assert [row['intent']['action_kind'] for row in budget.closeout_state(root)['actions']] == ['submit', 'confirm']


def test_delivery_admission_block_returns_status_from_closeout(tmp_path, monkeypatch):
    root, _, nodes = prepare_fixture(tmp_path)
    refs = delivery.freeze_sources(root, nodes)
    closeout_decision(root, refs)
    monkeypatch.setattr(delivery, 'invoke', lambda *args, **kwargs: pytest.fail('Blocked admission never invokes'))
    monkeypatch.setattr(budget, 'execution_blocked', lambda *args, **kwargs: True)
    result = controller.closeout(root)
    assert result['status'] == 'delivery_unknown' and not budget.closeout_state(root)['actions']


def test_unknown_call_does_not_prevent_candidate_audit_dispatch(tmp_path, monkeypatch):
    root = audit_fixture(tmp_path)
    job, payload = _closeout_audit_request(root)
    accept_unknown_call(root, step=2)
    effects = []
    def invoke(*args, **kwargs):
        effects.append(True)
        return dict(status='unknown', note='original_audit_response_unavailable', cleanup_confirmed=False,
            diagnostic='The original audit response was not received')
    monkeypatch.setattr(delivery, 'invoke', invoke)
    assert candidate_audit.execute(root, job, payload) == 'candidate_audit_unknown'
    assert effects == [True] and candidate_audit._outcome(root, 3)['accepted'] is True
