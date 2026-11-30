"""Pure successor control validation preserves exact stopped-attempt identities."""

import pytest

from execution_fixtures import execution_registry
from scidiscovery.research_loop import author_closeout as author,budget,contracts as c,execution,native
from scidiscovery.research_loop.experiment_client import record_directory


@pytest.fixture
def pure_upgrade(tmp_path):
    # Pure verifier fixtures only; these synthetic metadata records are not
    # accepted native execution or a sealed scientific result.
    root=tmp_path/'instance';root.mkdir();code=tmp_path/'launcher';code.write_text('old implementation')
    c.write(root/'settings.json',dict(native_launcher_argv=[str(code)]))
    c.write(root/'settings-identity.json',dict(path='settings.json'))
    c.write(root/'jobs/001.json',dict(step=1,role='W'))
    origin=execution.origin(root,1)
    for name,value in [('native-intent.json',{}),('native-outcome.json',dict(returncode=-15,stop_reason='token_limit',cleanup='observed_group_cleaned')),
                       ('usage.json',{}),('experiment-config.json',{})]:c.write(origin/name,value)
    calls=record_directory(root,1)/'calls/original';calls.mkdir(parents=True);(calls/'accepted.json').write_text('{}')
    old=dict(version=1,scope='author_closeout_only',context='new_context',step=1,source_attempt=0,
        job=author._ref(root,root/'jobs/001.json'),settings=author._ref(root,root/'settings.json'),
        original_intent=author._ref(root,origin/'native-intent.json'),original_outcome=author._ref(root,origin/'native-outcome.json'),
        original_usage=author._ref(root,origin/'usage.json'),original_experiment_config=author._ref(root,origin/'experiment-config.json'),
        calls=[author._ref(root,calls/'accepted.json')],implementation=[dict(path=str(code))])
    permit=root/'host-recovery/author-closeout/001.json';c.write(permit,old)
    first=origin/'continuations/001'
    c.write(first/'native-intent.json',dict(attempt=1,continuation_kind='author_closeout',context_mode='new_context',
        root_intent_ref=c.record_ref(root/old['original_intent']['path']),author_closeout=author._ref(root,permit),task_ref=c.record_ref(root/old['job']['path']),
        budget_slice=dict(boot_id='synthetic-pure-validator-boot')))
    for name in ('runner-process.json','native-process.json'):
        c.write(first/name,dict(task_ref=c.record_ref(first/'native-intent.json'),boot_id='synthetic-pure-validator-boot'))
    processes={name:c.record_ref(first/name) for name in ('runner-process.json','native-process.json')}
    for name,value in [('native-outcome.json',dict(returncode=-15,stop_reason='author_closeout_wall_limit',cleanup='observed_group_cleaned',execution_processes=processes)),
                       ('usage.json',{}),('usage-observation.json',{}),('native.jsonl',{})]:c.write(first/name,value)
    code.write_text('new implementation')
    value=dict(version=1,scope='author_closeout_successor_only',context='new_context',step=1,source_attempt=1,attempt=2,
        max_tokens=300,max_seconds=20,authorization_note='Exactly one successor.',authorization_statement='Finish the same task.',
        original_permit=author._ref(root,permit),
        source_originals={name:author._ref(root,first/name) for name in
            ('native-intent.json','native-outcome.json','usage.json','usage-observation.json','native.jsonl','runner-process.json','native-process.json')})
    return root,old,value,code,None


def test_exact_retained_upgrade_verifies_old_and_new_bytes_without_budget_sampling(pure_upgrade,monkeypatch):
    root,old,value,*_=pure_upgrade
    for module,name in [(budget,'snapshot'),(native,'usage'),(execution,'records')]:
        monkeypatch.setattr(module,name,lambda *a,**kw:pytest.fail('Pure upgrade validation must not sample usage or recurse'))
    assert author.validate_successor(root,value)==value
    c.write(author.successor_path(root,1),value)
    assert author.validate(root,old)==old


@pytest.mark.parametrize('tamper',['old_permit','source_outcome','next_attempt','runner_process','native_process','rebound_process','process_boot','source_context','source_root_intent','source_step'])
def test_author_successor_rejects_tampered_old_new_or_source_identity(pure_upgrade,tamper):
    root,old,value,code,archive=pure_upgrade
    if tamper=='old_permit':c.write(root/value['original_permit']['path'],dict(old,step=2))
    elif tamper=='source_outcome':c.write(root/value['source_originals']['native-outcome.json']['path'],dict(returncode=0))
    elif tamper in {'source_context','source_root_intent'}:
        path=root/value['source_originals']['native-intent.json']['path'];changed=c.read(path)
        changed['context_mode' if tamper=='source_context' else 'root_intent_ref']='unapproved'
        c.write(path,changed);value['source_originals']['native-intent.json']=author._ref(root,path)
    elif tamper=='source_step':
        path=root/value['original_permit']['path'];c.write(path,dict(old,step=2));value['original_permit']=author._ref(root,path)
    elif tamper in {'runner_process','native_process','rebound_process','process_boot'}:
        name='native-process.json' if tamper=='native_process' else 'runner-process.json'
        path=root/value['source_originals'][name]['path'];changed=c.read(path);changed['boot_id']='unapproved-boot';c.write(path,changed)
        if tamper in {'rebound_process','process_boot'}:value['source_originals'][name]=author._ref(root,path)
        if tamper=='process_boot':
            outcome=root/value['source_originals']['native-outcome.json']['path'];changed=c.read(outcome)
            changed['execution_processes'][name]=c.record_ref(path);c.write(outcome,changed)
            value['source_originals']['native-outcome.json']=author._ref(root,outcome)
    else:value['attempt']=3
    if tamper in {'source_outcome','runner_process','native_process','rebound_process','process_boot'}:
        assert author.validate_successor(root,value)==value
        with pytest.raises(ValueError):author.require_successor_eligibility(root,value)
    else:
        with pytest.raises(ValueError):author.validate_successor(root,value)


def test_author_successor_separates_scientific_turns_from_physical_transport_attempts(pure_upgrade, monkeypatch):
    root, old, _, _, _ = pure_upgrade
    origin = execution.origin(root, 1)
    first = origin / 'continuations/001'
    # Suppose turn 1 (attempt 1) crashed and was recovered once into attempt 2.
    second = origin / 'continuations/002'; second.mkdir()
    i1 = c.read(first / 'native-intent.json')
    i2 = dict(i1, attempt=2, continuation_kind='automatic_recovery', context_mode='same_session')
    c.write(second / 'native-intent.json', i2)
    for name in ('runner-process.json', 'native-process.json'):
        c.write(second / name, dict(task_ref=c.record_ref(second / 'native-intent.json'),
            boot_id='synthetic-pure-validator-boot'))
    processes = {name: c.record_ref(second / name) for name in ('runner-process.json', 'native-process.json')}
    for name, val in [
        ('native-outcome.json', dict(returncode=-15, stop_reason='author_closeout_wall_limit',
            cleanup='observed_group_cleaned', execution_processes=processes)),
        ('usage.json', {}), ('usage-observation.json', {}), ('native.jsonl', {}),
    ]:
        c.write(second / name, val)

    permit2 = dict(version=1, scope='author_closeout_successor_only', context='new_context',
        step=1, source_attempt=2, attempt=3, max_tokens=300, max_seconds=20,
        authorization_note='Successor after turn-1 recovery.', authorization_statement='Finish closeout.',
        original_permit=author._ref(root, root / 'host-recovery/author-closeout/001.json'),
        source_originals={name: author._ref(root, second / name) for name in
            ('native-intent.json', 'native-outcome.json', 'usage.json', 'usage-observation.json',
             'native.jsonl', 'runner-process.json', 'native-process.json')})

    # validate_successor must still inspect only permit metadata without reading outcome/usage/records.
    for module, name in [(budget, 'snapshot'), (native, 'usage'), (execution, 'records')]:
        monkeypatch.setattr(module, name, lambda *a, **kw: pytest.fail('Pure upgrade validation must not sample usage or recurse'))
    assert author.validate_successor(root, permit2) == permit2
    c.write(author.successor_path(root, 1), permit2)

    # Gap attempt != source_attempt + 1 stays rejected.
    with pytest.raises(ValueError, match='One explicit finite author successor authorization required'):
        author.validate_successor(root, dict(permit2, attempt=4))

    # Recovered turn 1, direct turn 2 (attempt 3), and recovered turn 2 (attempt 4) validate cleanly,
    # while a third direct author_closeout turn or wrong facts attempt is rejected.
    job = c.read(root / 'jobs/001.json')
    facts_path = origin / 'continuations/003/author-closeout-facts.json'
    c.write(facts_path, dict(calls=[]))
    succ_ref = author._ref(root, author.successor_path(root, 1))
    turn2 = dict(i1, attempt=3, continuation_kind='author_closeout', context_mode='new_context',
        author_closeout=succ_ref, author_closeout_facts=author._ref(root, facts_path))
    assert author.validate_intent(root, job, turn2) == permit2
    recovered_turn2 = dict(turn2, attempt=4, continuation_kind='automatic_recovery', context_mode='same_session')
    assert author.validate_intent(root, job, recovered_turn2) == permit2
    repaired_turn2 = dict(turn2, attempt=4, continuation_kind='repair', context_mode='same_session')
    assert author.validate_intent(root, job, repaired_turn2) == permit2

    third_direct = dict(turn2, attempt=4)
    with pytest.raises(ValueError, match='exact first or explicit second author turn'):
        author.validate_intent(root, job, third_direct)
    same_session_direct = dict(turn2, context_mode='same_session')
    with pytest.raises(ValueError, match='Author closeout accepted intent required'):
        author.validate_intent(root, job, same_session_direct)


def test_recovered_author_closeout_wall_limit_retains_turn_start_seconds(tmp_path, monkeypatch):
    from scidiscovery.research_loop import accepted_budget, controller, profiles
    from scidiscovery.research_loop.protocol import stage_scope_for_job

    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Retain author closeout turn start seconds across recovery.')
    launcher = tmp_path / 'fake-native'
    launcher.write_text('#!/bin/sh\nexit 0\n')
    launcher.chmod(0o700)
    options = dict(workspace='workspace-write', network=False, web='disabled', subagents=False)
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, [str(launcher)], max_tokens=1000, max_seconds=120,
        max_steps=6, model='fixture-no-model', reasoning_effort='high', search_policy=None,
        native_backend='codex', native_options=options, node_budget_mode='soft',
        node_budget_policy={role: dict(max_observed_tokens=500, max_seconds=60) for role in 'HWAE'})
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'author wall limit fixture')
    job = c.build_job(root, 1, 'W', [])
    settings = c.settings(root, job)
    origin = execution.origin(root, 1)
    work = c.workspace(root, 1)
    (work / 'work').mkdir(parents=True, exist_ok=True)
    permit1_path = root / 'host-recovery/author-closeout/001.json'
    permit1 = dict(version=1, scope='author_closeout_only', context='new_context', step=1,
        source_attempt=0, max_tokens=300, max_seconds=10)
    c.write(permit1_path, permit1)
    permit2_path = author.successor_path(root, 1)
    permit2 = dict(version=1, scope='author_closeout_successor_only', context='new_context', step=1,
        source_attempt=2, attempt=3, max_tokens=400, max_seconds=20)
    c.write(permit2_path, permit2)

    base_slice = budget.accept_node(root, job)
    c.write(origin / 'native-intent.json', dict(step=1,
        task_ref=c.record_ref(root / 'jobs/001.json'), budget_slice=base_slice))
    ref1 = author._ref(root, permit1_path)
    intent1 = dict(step=1, attempt=1, continuation_kind='author_closeout', context_mode='new_context',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profiles.binding(settings, job),
        task_ref=c.record_ref(root / 'jobs/001.json'), root_intent_ref=c.record_ref(origin / 'native-intent.json'),
        author_closeout=ref1, budget_slice=dict(base_slice, previous_seconds=0.0, previous_tokens=0))
    c.write(origin / 'continuations/001/native-intent.json', intent1)
    intent2 = dict(intent1, attempt=2, continuation_kind='automatic_recovery', context_mode='same_session',
        budget_slice=dict(base_slice, previous_seconds=4.0, previous_tokens=50))
    c.write(origin / 'continuations/002/native-intent.json', intent2)
    ref2 = author._ref(root, permit2_path)
    intent3 = dict(intent1, attempt=3, continuation_kind='author_closeout', context_mode='new_context',
        author_closeout=ref2, budget_slice=dict(base_slice, previous_seconds=15.0, previous_tokens=150))
    c.write(origin / 'continuations/003/native-intent.json', intent3)
    intent4 = dict(intent3, attempt=4, continuation_kind='automatic_recovery', context_mode='same_session',
        budget_slice=dict(base_slice, previous_seconds=18.0, previous_tokens=180))

    assert author.turn_start_seconds(root, job, intent1, permit=permit1) == 0.0
    baseline2 = author.turn_start_budget(root, job, intent2, permit=permit1)
    start2 = baseline2['previous_seconds']
    assert baseline2 == dict(previous_seconds=0.0, previous_tokens=0)
    assert author.turn_start_seconds(root, job, intent3, permit=permit2) == 15.0
    baseline4 = author.turn_start_budget(root, job, intent4, permit=permit2)
    assert baseline4 == dict(previous_seconds=15.0, previous_tokens=150)

    current_duration = [8.0]
    monkeypatch.setattr(budget, '_node_duration', lambda *a, **kw: current_duration[0])
    limits = budget.snapshot(root, settings)
    meter = dict(input_tokens=40, cached_input_tokens=0, output_tokens=10)
    author_limits = dict(max_observed_tokens=permit1['max_tokens'], max_seconds=permit1['max_seconds'])
    head = accepted_budget.read(root)
    facts = dict(settings=settings, head=head,
        shared=accepted_budget.usage_from_facts(head,
            job_rows=accepted_budget.load_usage_rows(head), current_native=None),
        stamp=budget.clock_stamp(), task=intent2['task_ref'],
        scope=stage_scope_for_job(root, job, task_ref=intent2['task_ref']),
        native_attempt=dict(number=2,
            execution_key=c.record_ref(origin / 'continuations/002/native-intent.json')),
        research_investment=None, final_return=None, closeout_preparation_seconds=None)
    shared_before = dict(facts['shared'])
    # The advice publisher and native deadline receive the same cumulative
    # observation, including the four seconds spent before transport recovery.
    limits['advance_seconds'] = (intent2['budget_slice']['advance_seconds']
        + current_duration[0] - intent2['budget_slice']['previous_seconds'])

    budget.write_node_hint(root, job, intent2, limits, meter, facts=facts, observed=True,
        author_limits=author_limits, author_start_seconds=start2,
        author_start_tokens=baseline2['previous_tokens'])
    hint_mid = c.read(work / 'work/budget-status.json')
    assert hint_mid['current_work_boundary'] == 'author_permit'
    assert hint_mid['target_state'] == 'near'
    assert facts['shared'] == shared_before
    assert hint_mid['current_work_active_seconds_available'] == pytest.approx(2.0)
    view_mid = native._shared_view_context(root, job, intent2, limits,
        author_permit=permit1, author_start_seconds=start2)
    assert view_mid.remaining_seconds() <= 2.0 + 1e-6

    current_duration[0] = 10.1
    limits['advance_seconds'] = (intent2['budget_slice']['advance_seconds']
        + current_duration[0] - intent2['budget_slice']['previous_seconds'])
    budget.write_node_hint(root, job, intent2, limits, meter, facts=facts, observed=True,
        author_limits=author_limits, author_start_seconds=start2,
        author_start_tokens=baseline2['previous_tokens'])
    hint_end = c.read(work / 'work/budget-status.json')
    assert hint_end['current_work_active_seconds_available'] == 0.0
    assert hint_end['target_state'] == 'reached'
    with pytest.raises(TimeoutError, match='hard deadline reached'):
        native._shared_view_context(root, job, intent2, limits,
            author_permit=permit1, author_start_seconds=start2)

    # An explicitly authorized successor starts an independent author target,
    # retaining all cumulative usage in the same shared accounting cut.
    limits['advance_seconds'] = intent4['budget_slice']['advance_seconds'] + 4.0
    budget.write_node_hint(root, job, intent4, limits, meter, facts=facts, observed=True,
        author_limits=dict(max_observed_tokens=400, max_seconds=20),
        author_start_seconds=baseline4['previous_seconds'],
        author_start_tokens=baseline4['previous_tokens'])
    successor_hint = c.read(work / 'work/budget-status.json')
    assert successor_hint['current_work_boundary'] == 'author_permit'
    assert successor_hint['current_work_active_seconds_available'] == pytest.approx(13.0)
    assert successor_hint['target_state'] == 'within'
    assert facts['shared'] == shared_before
    assert successor_hint['shared_observed_tokens_remaining_upper_bound'] == hint_mid['shared_observed_tokens_remaining_upper_bound']
