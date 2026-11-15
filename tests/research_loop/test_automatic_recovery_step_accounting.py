"""Automatic context replacement spends the original shared step allowance."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import accepted_budget as accepted, budget
from scidiscovery.research_loop import contracts as c, native, native_recovery
from test_automatic_recovery import outcome
from test_soft_node_budget import scene, start_clock


def accounting_scene(tmp_path, monkeypatch):
    """Prepare control originals only; no native process or model is started."""
    now = [100.]
    monkeypatch.setattr(budget, 'clock_stamp', lambda:dict(
        at_unix=1_800_000_000.+now[0], at_boottime=now[0], boot_id='accounting-fixture'))
    root = scene(tmp_path, resume=True, seconds=100, total_seconds=1000)
    budget.amend(root, max_steps=2, authorization_note='Exactly one shared recovery step remains.',
        authorization_statement='Set this local accounting fixture to two total shared steps.')
    job = c.build_job(root, 1, 'H', [])
    start_clock(root, 'Retain original consumption across automatic replacement')
    source = root/'native-evidence/001'
    intent = dict(task_ref=c.record_ref(root/'jobs/001.json'), budget_slice=budget.accept_node(root, job))
    accepted.accept_native(root, 1, source, intent)
    result = SimpleNamespace(root=root, job=job, source=source, original=intent, now=now,
        policy=native_recovery.policy(dict(max_attempts=3, max_retries=3)))
    settle(result, source, intent)
    return result


def settle(facts, record, intent):
    """Publish a metered abnormal exit through the real terminal accounting owner."""
    facts.now[0] += 5.
    meter = dict(input_tokens=7, cached_input_tokens=2, output_tokens=3)
    anchor = intent['budget_slice']
    report = dict(role='H', limits=anchor['limits'], usage_observed=True,
        dispatches=1+intent.get('attempt', 0), **meter,
        observed_tokens=anchor.get('previous_tokens', 0)+10,
        advance_seconds=anchor.get('previous_seconds', 0.)+5.)
    c.write(record/'usage.json', meter)
    c.write(record/'native-outcome.json', dict(outcome('invalid_api_key'), budget_slice=report))
    accepted.accept_terminal(facts.root, 1, record, meter=meter, unknown=False)


def automatic_request(facts, intents):
    used = native_recovery.counters(intents)
    choice = native_recovery.decision(outcome('invalid_api_key'), facts.policy, used,
        session_available=False, new_context_available=True)
    assert choice['action'] == 'retry' and choice['new_context'] == 'automatic_session_unavailable'
    return dict(action='retry', reason=choice['reason'], source_attempt=len(intents)-1,
        counters=used, startup_retry=False, wait_seconds=choice['delay_seconds'])


def successor(facts, *, kind='reentry', automatic=True):
    request = automatic_request(facts, [facts.original]) if automatic else None
    if request is not None:
        facts.now[0] += request['wait_seconds']
    anchor = budget.accept_continuation(facts.root, facts.job, [facts.source])
    intent = dict(task_ref=facts.original['task_ref'], attempt=1, continuation_kind=kind,
        context_mode='new_context', budget_slice=anchor)
    if request is not None:
        intent['automatic_recovery'] = request
    return facts.source/'continuations/001', intent


def assert_ledger_agrees(root, expected):
    events, _ = budget.audit_events(root)
    frozen = [event['head_updates']['continuation_count'] for event in events
        if event['kind'] == 'native_accept']
    assert frozen[-1] == accepted.read(root)['continuation_count']
    assert budget.used_steps(root) == expected
    head_events = accepted.AcceptedEvents(accepted.read(root))
    assert budget.used_steps(root, events=head_events) == expected


def test_one_shared_step_allows_one_automatic_context_then_blocks_second(tmp_path, monkeypatch):
    facts = accounting_scene(tmp_path, monkeypatch)
    root = facts.root
    assert budget.used_steps(root) == 1
    before = budget.snapshot(root)
    assert before['seconds_remaining'] > 900 and native.usage(root)['accounted_tokens'] == 10
    record, intent = successor(facts)
    assert intent['budget_slice']['previous_tokens'] == 10
    assert intent['budget_slice']['previous_seconds'] == 5.
    accepted.accept_native(root, 1, record, intent)
    assert accepted.read(root)['dispatch_count'] == 2
    assert_ledger_agrees(root, 2)
    settle(facts, record, intent)
    used = native_recovery.counters([facts.original, intent])
    assert used == dict(continues=0, retries=1, wait_seconds=5.)
    # Independent automatic caps still authorize another replacement. The
    # shared step owner must refuse it despite ample time and token balances.
    second = automatic_request(facts, [facts.original, intent])
    assert second['counters'] == used
    after = budget.snapshot(root)
    assert after['seconds_remaining'] > 900
    assert after['consumed_seconds'] > before['consumed_seconds']
    assert native.usage(root)['accounted_tokens'] == 20
    assert after['max_tokens']-native.usage(root)['accounted_tokens'] > 900
    with pytest.raises(budget.NodeBudgetUnavailable, match='worker_resume_budget_unavailable'):
        budget.accept_continuation(root, facts.job, [facts.source, record])
    assert accepted.read(root)['dispatch_count'] == 2
    assert native_recovery.counters([facts.original, intent]) == used
    assert_ledger_agrees(root, 2)


@pytest.mark.parametrize('kind,automatic,expected', [
    ('reentry', False, 1), ('reentry', True, 2), ('automatic_recovery', True, 2),
])
def test_existing_reentry_exemption_and_ordinary_automatic_charge(tmp_path, monkeypatch, kind, automatic, expected):
    facts = accounting_scene(tmp_path, monkeypatch)
    record, intent = successor(facts, kind=kind, automatic=automatic)
    accepted.accept_native(facts.root, 1, record, intent)
    assert accepted.read(facts.root)['dispatch_count'] == 2
    assert_ledger_agrees(facts.root, expected)


@pytest.mark.parametrize('crash_at', ['before_indexes', 'before_head'])
def test_automatic_context_acceptance_tail_preserves_one_step_and_consumption(
        tmp_path, monkeypatch, crash_at):
    facts = accounting_scene(tmp_path, monkeypatch)
    record, intent = successor(facts)
    root = facts.root
    before = accepted.read(root)
    head_bytes = (root/accepted.HEAD).read_bytes()
    with monkeypatch.context() as crash:
        if crash_at == 'before_indexes':
            def fail(*_args):
                raise OSError('fixture crash before indexes')
            crash.setattr(accepted, '_install_indexes', fail)
        else:
            replace = accepted._replace
            def fail(path, value):
                if Path(path) == root/accepted.HEAD:
                    raise OSError('fixture crash before head')
                return replace(path, value)
            crash.setattr(accepted, '_replace', fail)
        with pytest.raises(OSError, match='fixture crash'):
            accepted.accept_native(root, 1, record, intent)
    assert (root/accepted.HEAD).read_bytes() == head_bytes
    pending = accepted.read(root)
    assert pending.pending is not None and pending['seq'] == before['seq']+1
    assert pending['continuation_count'] == before['continuation_count']+1
    assert pending['usage'] == before['usage']
    assert pending.control_file(record/'native-intent.json') == intent
    assert budget.used_steps(root) == 2
    with budget._ledger_writer(root):
        accepted.recover(root, pending)
    cold = accepted.read(root)
    assert cold.pending is None and cold['seq'] == pending['seq']
    assert cold['continuation_count'] == 1 and cold['usage'] == before['usage']
    accepted.accept_native(root, 1, record, intent)
    assert accepted.read(root)['seq'] == cold['seq']  # Exact acceptance is idempotent.
    assert_ledger_agrees(root, 2)


def test_legacy_accepted_automatic_reentry_keeps_its_original_zero_charge(tmp_path, monkeypatch):
    facts = accounting_scene(tmp_path, monkeypatch)
    record, intent = successor(facts)
    root = facts.root
    # Produce the pre-fix event's original serialized accounting. No old
    # instance is migrated, and the reader must not infer a new historical cost.
    append = accepted.append
    with monkeypatch.context() as legacy:
        def old_accept(*args, kind, updates=None, **kwargs):
            if kind == 'native_accept':
                updates = dict(updates, continuation_count=0)
            return append(*args, kind=kind, updates=updates, **kwargs)
        legacy.setattr(accepted, 'append', old_accept)
        accepted.accept_native(root, 1, record, intent)
    event_path = root/'control-ledger'/f'{accepted.read(root)["seq"]:06d}.json'
    event_bytes = event_path.read_bytes()
    assert_ledger_agrees(root, 1)
    settle(facts, record, intent)
    second_request = automatic_request(facts, [facts.original, intent])
    facts.now[0] += second_request['wait_seconds']
    anchor = budget.accept_continuation(root, facts.job, [facts.source, record])
    assert anchor['previous_tokens'] == 20 and anchor['previous_seconds'] == 10.
    next_intent = dict(intent, attempt=2, budget_slice=anchor, automatic_recovery=second_request)
    accepted.accept_native(root, 1, facts.source/'continuations/002', next_intent)
    assert native_recovery.counters([facts.original, intent, next_intent])['retries'] == 2
    assert event_path.read_bytes() == event_bytes
    assert_ledger_agrees(root, 2)
