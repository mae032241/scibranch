"""Bounded author recovery preserves terminal calls and denies native effects."""

import sys

import pytest

from execution_fixtures import execution_registry, remote_registry
from scidiscovery.research_loop import author_closeout,budget,contracts as c,native
from scidiscovery.research_loop.experiment_client import record_directory
from test_composed_execution_results import composed_registry
from test_operator_usage_reserve import unknown_original


def test_author_start_requires_positive_actual_shared_balance(unknown_original):
    root,record,_=unknown_original
    receipt=dict(pid=999999999,start_ticks=1,pgid=999999999,sid=999999999,ppid=1,
        boot_id=budget.clock_stamp()['boot_id'],task_ref=c.record_ref(root/'jobs/001.json'))
    for name in ('runner-process.json','native-process.json'):c.write(record/name,receipt)
    meter=native.usage(root)
    assert meter['observed_tokens']==meter['accounted_tokens']==120 and meter['unknown_steps']==[1]
    budget.amend(root,max_tokens=meter['observed_tokens'],authorization_note='Reported usage has reached its actual ceiling.')
    before={p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    with pytest.raises(ValueError,match='Finite author closeout and delivery reserve exceed remaining authorization'):
        author_closeout.start(root,1,max_tokens=10,max_seconds=10,authorization_note='Explicit bounded author closeout')
    assert before=={p:p.read_bytes() for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('worker_view_version',[None,1])
def test_author_call_cache_still_enumerates_new_originals(tmp_path,worker_view_version):
    root=tmp_path;job=dict(step=1,role='W')
    if worker_view_version is not None:
        job['worker_view_version']=worker_view_version
    c.write(root/'jobs/001.json',job)
    directory=record_directory(root,1)/'calls/original'
    directory.mkdir(parents=True);(directory/'accepted.json').write_text('first')
    original=author_closeout._calls(root,1)
    assert author_closeout._calls(root,1)==original
    (directory/'new-original.json').write_text('new')
    assert author_closeout._calls(root,1)!=original
    refreshed=author_closeout._calls(root,1)
    added=directory.parent/'new-call';added.mkdir()
    (added/'accepted.json').write_text('another call')
    updated=author_closeout._calls(root,1)
    assert len(updated)==len(refreshed)+1
    assert author_closeout._ref(root,added/'accepted.json') in updated


@pytest.mark.parametrize('process,cleanup,bridge_stopped,release', [
    (object(), 'observed_group_cleaned', True, True),
    (object(), 'cleanup_unknown', True, False),
    (object(), 'observed_group_cleaned', False, False),
    (None, 'observed_group_cleaned', True, False),
])
def test_export_release_requires_confirmed_reader_shutdown(
        tmp_path, monkeypatch, process, cleanup, bridge_stopped, release):
    from scidiscovery.research_loop import code_versions
    removed = []
    monkeypatch.setattr(code_versions, 'cleanup_export',
        lambda root, step, call_id: removed.append((root, step, call_id)))
    native._cleanup_code_exports(tmp_path, [(2, 'a'*32)], launch_started=True,
        process=process, cleanup=cleanup, bridge_stopped=bridge_stopped)
    assert removed == ([(tmp_path, 2, 'a'*32)] if release else [])


@pytest.mark.process_e2e
def test_native_managed_cleanup_unknown_preserves_code_exports(tmp_path, monkeypatch, composed_registry):
    import sys
    from scidiscovery.research_loop import accepted_budget, code_versions, controller, execution, local_experiments, profiles, shared_input_views
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Retain exports until managed readers stop.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,[sys.executable,'-c','import sys; sys.stdin.read()'],
        native_backend='protocol',model='deterministic-protocol-fixture',reasoning_effort=None,service_tier=None,
        max_tokens=5000,max_seconds=180,max_steps=8,
        node_budget_policy={role:dict(max_observed_tokens=1000,max_seconds=30) for role in 'HWAE'},
        execution_config=dict(executor='composed_execution:fixture',configuration=dict(synchronous=True)))
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','fixture')
    job=c.build_job(root,1,'W',[]);record=execution.origin(root,1)
    anchor=budget.accept_node(root,job)
    intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        **profiles.binding(c.settings(root,job),job),budget_slice=anchor)
    accepted_budget.accept_native(root,1,record,intent)
    selected=[];removed=[]
    def materialize(root, code, *, context=None, exports=None):
        selected.append((1,'a'*32));exports.extend(selected)
        return []
    monkeypatch.setattr(shared_input_views,'materialize_selected_code',materialize)
    monkeypatch.setattr(local_experiments,'cleanup',lambda *_:'cleanup_unknown')
    monkeypatch.setattr(code_versions,'cleanup_export',lambda *a,**kw:removed.append((a,kw)))
    with pytest.raises(RuntimeError):
        native.run_native(root,1)
    outcome=c.read(record/'native-outcome.json')
    assert outcome['native_started'] and outcome['returncode']==0 and not outcome['terminal_observed']
    assert outcome['stop_reason']==outcome['cleanup']=='cleanup_unknown'
    assert selected==[(1,'a'*32)] and removed==[]


@pytest.mark.parametrize('changed', ['origin_author', 'lost_author', 'changed_author', 'lost_source'])
def test_current_owner_binds_accepted_author_chain_before_scientific_reads(tmp_path, monkeypatch, changed):
    """The row publisher freezes bytes; the inventory owner binds their lineage.

    These deliberately incomplete rows cannot qualify science. Each negative
    control stops before any missing native outcome or permit is acquired.
    """
    from scidiscovery.research_loop import accepted_budget, controller, execution

    public = tmp_path/'public'; public.mkdir()
    objective = public/'objective.md'; objective.write_text('Bind accepted native author lineage.')
    root = tmp_path/'instance'
    controller.prepare(root,objective,public,['fixture-never-launch'],max_tokens=1000,
        max_seconds=200,max_steps=5,model='fixture',reasoning_effort='high',
        node_budget_policy={role:dict(max_observed_tokens=100,max_seconds=20) for role in 'HWAE'})
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','fixture')
    c.build_job(root,1,'W',[])
    first = execution.origin(root,1)
    task = c.record_ref(root/'jobs/001.json')
    original = dict(task_ref=task)
    proof = dict(path='host-recovery/author-closeout/001.json',size_bytes=1)
    if changed == 'origin_author':
        original.update(author_closeout=proof)
    accepted_budget.accept_native(root,1,first,original)
    if changed != 'origin_author':
        accepted_budget.accept_terminal(root,1,first,meter=None,unknown=True)
        author_path = first/'continuations/001'
        author = dict(task_ref=task,attempt=1,continuation_kind='author_closeout',
            context_mode='new_context',author_closeout=proof,
            root_intent_ref=c.record_ref(first/'native-intent.json'),
            previous={'native-intent.json':c.record_ref(first/'native-intent.json')})
        accepted_budget.accept_native(root,1,author_path,author)
        accepted_budget.accept_terminal(root,1,author_path,meter=None,unknown=True)
        inherited = dict(author,attempt=2,continuation_kind='automatic_recovery',
            context_mode='same_session',
            previous={'native-intent.json':c.record_ref(author_path/'native-intent.json')},
            scope_source_ref=c.record_ref(author_path/'native-intent.json'))
        if changed == 'lost_author':inherited.pop('author_closeout')
        elif changed == 'changed_author':inherited['author_closeout']=dict(path='changed',size_bytes=1)
        else:inherited.pop('scope_source_ref')
        accepted_budget.accept_native(root,1,first/'continuations/002',inherited)
    monkeypatch.setattr(author_closeout,'verify_intent',lambda *a,**kw:
        pytest.fail('Invalid accepted chain reached scientific authorization acquisition'))
    expected = ('Original native intent cannot acquire author closeout scope'
        if changed == 'origin_author' else 'changed its exact author closeout scope')
    with pytest.raises(ValueError,match=expected):
        c.accept_current_inventory(root,1)


def test_author_closeout_turn1_and_turn2_recover_with_wait_fn_and_typed_incomplete_error(tmp_path, monkeypatch, remote_registry):
    import json
    from scidiscovery.research_loop import (accepted_budget, backends, configuration_updates,
        continuation, controller, execution, experiments, native_recovery, profiles, runtime)
    from scidiscovery.research_loop.native_usage import stream_binding

    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective.md'; objective.write_text('Recover author closeout turns cleanly.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=1000, max_seconds=200, max_steps=10,
        model='fixture', reasoning_effort='high', search_policy=None, node_budget_mode='soft',
        node_budget_policy={role: dict(max_observed_tokens=500, max_seconds=60) for role in 'HWAE'})
    c.write(root / 'host-started.json', budget.clock_stamp()); budget.transition(root, 'advance', 'fixture')
    job = c.build_job(root, 1, 'W', [])
    settings = c.settings(root, job)
    record = execution.origin(root, 1)
    work = c.workspace(root, 1)
    c.write(record / 'science-result.schema.json', c.result_schema('W', settings['handoff_protocol'],
        **c.response_options(job)))
    anchor = budget.accept_node(root, job)
    intent0 = dict(task_ref=c.record_ref(root / 'jobs/001.json'),
        **profiles.binding(settings, job),
        **({'budget_slice': anchor} if anchor is not None else {}))
    c.write(record / 'native-intent.json', intent0)
    accepted_budget.accept_native(root, 1, record, intent0)
    experiments.configure(root, 1, 'remote_execution:fixture', {}, work / 'work/experiment-config.json')
    cfg = c.read(record / 'experiment-config.json')
    if sys.platform == 'darwin':
        from scidiscovery.research_loop import access_plan, mac_input_view, shared_input_views
        options = dict(workspace='workspace-write', web='disabled')
        original = shared_input_views.load_source_facts(root, job, work,
            native=dict(record=record, intent=intent0), policy=settings)
        with mac_input_view.task_view(original, code_mounts=[], options=options):
            assert (work / 'inputs/global/objective.md').samefile(objective)
    experiments.dispatch(
        cfg,
        work / 'inputs/global/objective.md',
        mechanism=dict(
            declarations=[dict(mechanism_ref='w001.m1', action='declare',
                question='Measure synthetic author closeout fixture response.')],
            mechanism_ref='w001.m1',
            experiment_question=dict(
                question='Measure synthetic author closeout fixture response.',
                change_criterion='Confirm retained synthetic observation.'),
        ),
    )

    if sys.platform == 'darwin':
        mac_input_view.retire(root, work)
    terminal = author_closeout.terminal_facts(root, 1, with_records=True)
    read = c.read
    with monkeypatch.context() as projection:
        def read_without_reopening(path):
            assert path.name not in {'accepted.json', 'completed.json', 'execution-observation.json',
                'experiment-config.json'}
            return read(path)
        projection.setattr(c, 'read', read_without_reopening)
        scientific = author_closeout._science_facts(root, 1, terminal,
            context_entries=None, context_directory=None)
        assert scientific['calls'][0]['call_id'] == terminal['facts']['calls'][0]['call_id']
    boot_id = budget.clock_stamp()['boot_id']
    receipt0 = dict(pid=999999999, start_ticks=1, pgid=999999999, sid=999999999, ppid=1,
        boot_id=boot_id, task_ref=c.record_ref(root / 'jobs/001.json'))
    for name in ('runner-process.json', 'native-process.json'):
        c.write(record / name, receipt0)
    usage0 = dict(input_tokens=10, cached_input_tokens=0, output_tokens=5)
    obs0 = dict(coverage='terminal', tokens=usage0)
    c.write(record / 'usage.json', usage0)
    c.write(record / 'usage-observation.json', obs0)
    (record / 'native.jsonl').write_text('{"type":"turn.failed","error":{"code":"token_limit"}}\n')
    report0 = dict(budget.node_report(root, job, intent0, usage0), usage_observed=True)
    c.write(record / 'native-outcome.json', dict(returncode=-15, stop_reason='token_limit',
        terminal_observed=False, native_started=True, native_activity_observed=False,
        thread_id='fixture-thread', cleanup='observed_group_cleaned', metering=obs0,
        native_stream=stream_binding(record / 'native.jsonl'),
        execution_processes={name: c.record_ref(record / name) for name in ('runner-process.json', 'native-process.json')},
        budget_slice=report0, usage=dict(unknown_steps=[])))
    monkeypatch.setattr(budget, 'execution_blocked', lambda *a, **k: False)
    monkeypatch.setattr(configuration_updates, 'for_step', lambda r, s: dict(settings,
        resume_policy=dict(max_attempts=1, output_repair=True, protocol='codex_exec_v1',
            usage_scope='turn', automatic_recovery=native_recovery.policy({}), launcher_files=[])))
    monkeypatch.setattr(continuation, '_step_job_policy', lambda root, step:
        (c.read(root / 'jobs' / f'{step:03d}.json'), configuration_updates.for_step(root, step), accepted_budget.read(root)))
    cap = backends.Codex.recovery_capability
    monkeypatch.setattr(backends.Codex, 'recovery_capability', lambda self, kind:
        dict(status='supported', mechanism='synthetic_recovery_peer')
        if kind in {'automatic_recovery', 'resume'} else cap(self, kind))
    session_home = root / 'fixture-native-home'
    session = dict(thread_id='original', home=str(session_home),
        path=str(session_home / 'sessions/original.jsonl'))
    monkeypatch.setattr(continuation, '_automatic_session', lambda *_: session)

    def write_turn_files(turn_record, intent, *, returncode, stop_reason, terminal_observed=False,
            native_failure=None, science=None):
        binding = c.record_ref(turn_record / 'native-intent.json')
        for offset, name in enumerate(('runner-process.json', 'native-process.json')):
            pid = 999999900 + intent['attempt'] * 10 + offset
            c.write(turn_record / name, dict(pid=pid,
                start_ticks=10 + intent['attempt'], pgid=pid, sid=pid, ppid=1,
                boot_id=boot_id, task_ref=binding))
        turn_meter = dict(input_tokens=4, cached_input_tokens=0, output_tokens=2)
        c.write(turn_record / 'usage.json', turn_meter)
        c.write(turn_record / 'usage-observation.json', dict(coverage='terminal', tokens=turn_meter))
        stream_text = (json.dumps(dict(type='turn.failed', error=dict(code='rate_limit_exceeded'))) + '\n'
            if native_failure is not None else '{"type":"turn.completed"}\n')
        (turn_record / 'native.jsonl').write_text(stream_text)
        report = dict(budget.node_report(root, job, intent, turn_meter), usage_observed=True)
        out = dict(returncode=returncode, stop_reason=stop_reason, terminal_observed=terminal_observed,
            native_started=True, native_activity_observed=False, thread_id='original',
            native_identity=dict(session=session, home=session['home'], path=session['path']),
            native_thread_event=dict(type='thread.started', thread_id=session['thread_id']),
            cleanup='observed_group_cleaned', native_failure=native_failure,
            native_stream=stream_binding(turn_record / 'native.jsonl'),
            execution_processes={
                name: c.record_ref(turn_record / name) for name in ('runner-process.json', 'native-process.json')},
            budget_slice=report, usage=dict(unknown_steps=[]), metering=dict(coverage='terminal'))
        if science is not None:
            c.write(turn_record / 'science-output.json', science)
            out.update(output_status='present', raw_ref=c.file_ref(turn_record / 'science-output.json'))
        c.write(turn_record / 'native-outcome.json', out)
        return turn_meter

    def check_darwin_author_view(rec, intent):
        permit, context = author_closeout.load_intent_eligibility(root, job, intent)
        assert permit['scope'] == ('author_closeout_only' if intent['attempt'] == 1
                                   else 'author_closeout_successor_only')
        sources = shared_input_views.load_source_facts(root, job, work,
            native=dict(record=rec, intent=intent), input_policy=context['input_policy'],
            author_facts=context)
        task = (work / 'science-task.json').read_bytes()
        retained = work / 'work/retained-experiments'
        with mac_input_view.task_view(sources, code_mounts=[], options=options) as (plan, _):
            assert (work / access_plan.AUTHOR_TASK).samefile(context['directory'] / 'science-task.json')
            assert retained in plan.live_readonly
            output, = (entry for entry in plan.inputs if entry.destination.is_relative_to(retained)
                       and entry.destination.name == 'original')
            assert output.destination == output.source and not output.source.is_symlink()
        mac_input_view.retire(root, work)
        assert not mac_input_view.registered(root, work)
        assert output.source.read_bytes() == objective.read_bytes()
        assert (work / 'science-task.json').read_bytes() == task

    # 1. Start author turn 1 with wait_fn and HEAD publication; simulate transient failure.
    seen_starts = []
    def fake_runtime_start(inst, step, attempt=0):
        seen_starts.append(attempt)
        rec = execution.record(inst, step, attempt)
        cur_intent = c.read(rec / 'native-intent.json')
        if sys.platform == 'darwin':
            check_darwin_author_view(rec, cur_intent)
        if attempt == 1:
            write_turn_files(rec, cur_intent, returncode=1, stop_reason='native_failure_event',
                native_failure=native_recovery.classify(dict(type='turn.failed', code='rate_limit_exceeded')))
        elif attempt == 3:
            write_turn_files(rec, cur_intent, returncode=1, stop_reason='native_failure_event',
                native_failure=native_recovery.classify(dict(type='turn.failed', code='rate_limit_exceeded')))

    monkeypatch.setattr(runtime, 'start', fake_runtime_start)
    res1 = author_closeout.start(root, 1, max_tokens=50, max_seconds=10,
        authorization_note='Explicit author turn 1', wait_fn=lambda inst, step: 'turn1-crashed')
    assert res1 == 'turn1-crashed' and seen_starts == [1]
    assert accepted_budget.read(root)['current_native']['record'] == 'native-evidence/001/continuations/001'

    # 2. Recover turn 1 once (attempt=2) and hit author_closeout_wall_limit cleanly.
    p1 = record / 'continuations/001'
    i1 = c.read(p1 / 'native-intent.json')
    permit = c.read(root / i1['author_closeout']['path'])
    job_path, config_path = root / 'jobs/001.json', record / 'experiment-config.json'
    opened = []
    path_type = type(root)
    original_open = path_type.open
    def counted_open(path, *args, **kwargs):
        if path in (job_path, config_path):
            opened.append(path)
        return original_open(path, *args, **kwargs)
    with monkeypatch.context() as counts:
        counts.setattr(path_type, 'open', counted_open)
        assert author_closeout.require_original_eligibility(root, permit) == permit
        assert opened.count(job_path) == opened.count(config_path) == 1
        opened.clear()
        assert author_closeout.load_intent_eligibility(root, job, i1)[0] == permit
        assert opened.count(job_path) == opened.count(config_path) == 1
    m1 = c.read(p1 / 'usage.json')
    accepted_budget.accept_terminal(root, 1, p1, meter=m1, unknown=False)
    t2, s2 = budget._attempt_consumption(root, job, [record, p1])
    p2 = record / 'continuations/002'; p2.mkdir()
    (p2 / 'experiment-config.json').write_bytes((p1 / 'experiment-config.json').read_bytes())
    (p2 / 'experiment-config.json').chmod(0o400)
    i2 = dict(step=1, attempt=2, continuation_kind='automatic_recovery', context_mode='same_session',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        native_profile=i1['native_profile'], task_ref=i1['task_ref'],
        root_intent_ref=i1['root_intent_ref'], previous=execution.proof(p1),
        scope_source_ref=c.record_ref(p1 / 'native-intent.json'),
        session=session,
        budget_slice=dict(i1['budget_slice'], boot_id=boot_id, advance_seconds=budget.snapshot(root)['advance_seconds'],
            previous_tokens=t2, previous_seconds=s2),
        author_closeout=i1['author_closeout'], worker_view_version=i1['worker_view_version'],
        author_closeout_science_facts=i1['author_closeout_science_facts'],
        author_context_version=i1['author_context_version'],
        author_closeout_science_context=i1['author_closeout_science_context'],
        automatic_recovery=dict(action='retry', reason='native_temporary', startup_retry=False,
            source_attempt=1, counters=dict(continues=0, retries=0, wait_seconds=0.), wait_seconds=0.))
    accepted_budget.accept_native(root, 1, p2, i2)
    write_turn_files(p2, i2, returncode=-15, stop_reason='author_closeout_wall_limit')
    assert execution.validate_records(root, 1) == [record, p1, p2]

    # 3. Start author turn 2 against recovered attempt=2 -> source_attempt=2, attempt=3.
    res2 = author_closeout.start_successor(root, 1, max_tokens=50, max_seconds=10,
        authorization_note='Explicit author turn 2', authorization_statement='Finish same closeout after turn-1 recovery.',
        wait_fn=lambda inst, step: 'turn2-crashed')
    assert res2 == 'turn2-crashed' and seen_starts == [1, 3]
    succ_permit = c.read(author_closeout.successor_path(root, 1))
    assert succ_permit['source_attempt'] == 2 and succ_permit['attempt'] == 3
    p3 = record / 'continuations/003'
    assert accepted_budget.read(root)['current_native']['record'] == 'native-evidence/001/continuations/003'

    # Incomplete native turn 3 raises typed IncompleteNativeTurnError rather than integrity ValueError.
    with pytest.raises(c.IncompleteNativeTurnError) as incomplete:
        c.seal_result_from_inventory(root, 1, inventory=c.accept_current_inventory(root, 1))
    assert isinstance(incomplete.value, ValueError)
    assert incomplete.value.record == p3 and incomplete.value.outcome['returncode'] == 1

    # 4. Recover turn 2 (attempt=4) and seal cleanly; tampered science-output remains plain ValueError.
    i3 = c.read(p3 / 'native-intent.json')
    t4, s4 = budget._attempt_consumption(root, job, [record, p1, p2, p3])
    p4 = record / 'continuations/004'; p4.mkdir()
    (p4 / 'experiment-config.json').write_bytes((p3 / 'experiment-config.json').read_bytes())
    (p4 / 'experiment-config.json').chmod(0o400)
    i4 = dict(step=1, attempt=4, continuation_kind='automatic_recovery', context_mode='same_session',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        native_profile=i3['native_profile'], task_ref=i3['task_ref'],
        root_intent_ref=i3['root_intent_ref'], previous=execution.proof(p3),
        scope_source_ref=c.record_ref(p3 / 'native-intent.json'),
        session=session,
        budget_slice=dict(i3['budget_slice'], boot_id=boot_id, advance_seconds=budget.snapshot(root)['advance_seconds'],
            previous_tokens=t4, previous_seconds=s4),
        author_closeout=i3['author_closeout'], author_closeout_facts=i3['author_closeout_facts'],
        worker_view_version=i3['worker_view_version'],
        author_closeout_science_facts=i3['author_closeout_science_facts'],
        author_context_version=i3['author_context_version'],
        author_closeout_science_context=i3['author_closeout_science_context'],
        automatic_recovery=dict(action='retry', reason='native_temporary', startup_retry=False,
            source_attempt=3, counters=dict(continues=0, retries=1, wait_seconds=0.), wait_seconds=0.))
    accepted_budget.accept_native(root, 1, p4, i4)
    legacy_facts = 'author-closeout-facts.json'
    legacy_turn2_prompt, _, _ = native.render_scientific_request(
        {k: v for k, v in job.items() if k != 'worker_view_version'}, dict(step=1, role='W'),
        {k: v for k, v in i4.items() if k != 'worker_view_version'},
        backend_name='codex', instruction_transport='flag',
        author=dict(facts=legacy_facts, limits=dict(max_observed_tokens=50, max_seconds=10)))
    assert legacy_facts in legacy_turn2_prompt
    write_turn_files(p4, i4, returncode=0, stop_reason=None, terminal_observed=True,
        science=dict(summary='Recovered author turn 2.', scientific_result='Preserved original calls cleanly.',
            limitations=['Fixture closeout limit.'], stage_intent='decision'))
    assert execution.validate_records(root, 1) == [record, p1, p2, p3, p4]

    # Existing scientific publication acceptance, rather than transport
    # recovery, owns the decision-only author response restriction.
    decision = c.read(p4/'science-output.json')
    completed_outcome = c.read(p4/'native-outcome.json')
    c.write(p4/'science-output.json',dict(decision,stage_intent='continue'))
    c.write(p4/'native-outcome.json',dict(completed_outcome,raw_ref=c.file_ref(p4/'science-output.json')))
    with pytest.raises(ValueError,match='Author closeout cannot reopen exploration or consultation'):
        c.accept_current_inventory(root,1)
    c.write(p4/'science-output.json',decision)
    c.write(p4/'native-outcome.json',completed_outcome)
    inv4 = c.accept_current_inventory(root, 1)
    # Installed ledger recovery does not reread every control original. The
    # acquisition owner must compare both original and continuation bytes with
    # the accepted rows before accepting any new native result facts.
    for path, original_intent in ((record/'native-intent.json',intent0),
            (p4/'native-intent.json',i4)):
        original_bytes=path.read_bytes()
        c.write(path,dict(original_intent,author_closeout=dict(path='changed',size_bytes=1)))
        try:
            with pytest.raises(ValueError,match='Accepted native original intent changed'):
                c.accept_current_inventory(root,1)
        finally:
            path.chmod(0o600)
            path.write_bytes(original_bytes)
            path.chmod(0o400)
    # Once the owner accepts the author tuple, each internal consumer must use
    # it without touching the permit or original-permit records again.
    verified = inv4.author_verified
    assert verified is not None
    permit_path = root / verified[0]['path']
    permit_bytes = permit_path.read_bytes()
    c.write(permit_path, dict(verified[1], step=2))
    with pytest.raises(ValueError):
        author_closeout.verify_intent(root, job, i4)
    permit_path.chmod(0o600)
    permit_path.write_bytes(permit_bytes)
    permit_path.chmod(0o400)

    from pathlib import Path
    author_paths = {permit_path, root / verified[1]['original_permit']['path']}
    def prohibit_author_io(consumer):
        for name in ('read_text', 'read_bytes', 'stat', 'lstat', 'resolve', 'exists', 'is_symlink'):
            original = getattr(Path, name)
            def guarded(path, *args, _original=original, **kwargs):
                if path in author_paths:
                    pytest.fail('Internal consumer probed an accepted author original')
                return _original(path, *args, **kwargs)
            consumer.setattr(Path, name, guarded)
    with monkeypatch.context() as consumer:
        prohibit_author_io(consumer)
        consumer.setattr(author_closeout, '_check', lambda *a, **kw:
            pytest.fail('Internal author consumers reopened accepted originals'))
        continuation.validate_automatic(root, 1, i4, prior_record=p3,
            prior_intents=[intent0, i1, i2, i3], accepted_intent=i4,
            settings=configuration_updates.for_step(root, 1), job=job,
            final_boundary=(False, True), author_verified=verified)
        home = root / 'accepted-native-home'
        consumer.setattr(execution, 'home_from_intent', lambda *a, **kw: home)
        selected = dict(thread_id='original', home=str(home))
        reentry = dict(i4, continuation_kind='reentry', session=selected,
            interruption=dict(path=str(p3 / 'interruption.json')))
        reentry.pop('automatic_recovery')
        saved = dict(advance_seconds=i4['budget_slice']['advance_seconds'],
            budget_slice=dict(observed_tokens=i4['budget_slice']['previous_tokens'],
                advance_seconds=i4['budget_slice']['previous_seconds']))
        reentry_args = dict(saved=saved, original=i3, settings=settings,
            source_session=selected, accepted_anchor=reentry['budget_slice'],
            accepted_intent=reentry, author_verified=verified)
        continuation.validate_reentry_from_facts(root, job, reentry, p3, **reentry_args)
        with pytest.raises(ValueError, match='accepted intent required'):
            continuation.validate_reentry_from_facts(root, job,
                dict(reentry, author_closeout=dict(path='changed', size_bytes=0)), p3, **reentry_args)
        with pytest.raises(ValueError, match='scope'):
            continuation.validate_automatic(root, 1, dict(i4, scope_source_ref=dict(path='changed')),
                prior_record=p3, prior_intents=[intent0, i1, i2, i3],
                settings=configuration_updates.for_step(root, 1), job=job,
                final_boundary=(False, True), author_verified=verified)
    # Tampered raw output raises plain ValueError, not IncompleteNativeTurnError.
    orig_raw = (p4 / 'science-output.json').read_bytes()
    (p4 / 'science-output.json').chmod(0o600)
    (p4 / 'science-output.json').write_text('{"tampered":true}')
    with pytest.raises(ValueError) as integrity_err:
        c.seal_result_from_inventory(root, 1, inventory=inv4)
    assert type(integrity_err.value) is ValueError and not isinstance(integrity_err.value, c.IncompleteNativeTurnError)
    (p4 / 'science-output.json').write_bytes(orig_raw)
    (p4 / 'science-output.json').chmod(0o400)
    with monkeypatch.context() as consumer:
        prohibit_author_io(consumer)
        consumer.setattr(author_closeout, '_check', lambda *a, **kw:
            pytest.fail('Seal reopened accepted author originals'))
        inv4.author_verified=None
        with pytest.raises(ValueError,match='accepted authorization facts'):
            c.seal_result_from_inventory(root,1,inventory=inv4)
        inv4.author_verified=(dict(path='changed',size_bytes=1),verified[1],verified[2])
        with pytest.raises(ValueError,match='accepted intent required'):
            c.seal_result_from_inventory(root,1,inventory=inv4)
        inv4.author_verified=verified
        sealed = c.seal_result_from_inventory(root, 1, inventory=inv4)
    assert sealed['stage_intent'] == 'decision' and (record / 'result-identity.json').exists()


@pytest.mark.parametrize('version,entry', [
    (None, 'start'),
    (2, 'new_successor'),
    (None, 'pending_successor'),
    (2, 'accepted_successor'),
])
def test_author_launch_version_gate_precedes_permit_and_accounting(tmp_path, monkeypatch, version, entry):
    from scidiscovery.research_loop import configuration_updates,execution,runtime
    root=tmp_path/'instance';origin=root/'native-evidence/001'
    job=dict(step=1,role='W')
    if version is not None:job['task_view_version']=version
    attempts=[origin,origin/'continuations/001']
    permit=dict(step=1,attempt=2,max_tokens=10,max_seconds=10,
        authorization_note='Explicit author',authorization_statement='Original authorization')
    monkeypatch.setattr(c,'read_job',lambda *_args,**_kw:job)
    monkeypatch.setattr(author_closeout,'_author_task',lambda *_:(job,dict(policy={})))
    monkeypatch.setattr(configuration_updates,'for_step',lambda *_: {})
    monkeypatch.setattr(execution,'origin',lambda *_:origin)
    monkeypatch.setattr(execution,'records',lambda *_:attempts)
    monkeypatch.setattr(author_closeout,'_ref',lambda root,path:dict(path=str(path.relative_to(root)),size_bytes=0))
    monkeypatch.setattr(author_closeout,'validate_successor',lambda root,value:value)
    launches=[];writes=[];transitions=[]
    monkeypatch.setattr(runtime,'start',lambda *a,**kw:launches.append((a,kw)))
    monkeypatch.setattr(budget,'transition',lambda *a,**kw:transitions.append((a,kw)))
    path=author_closeout.successor_path(root,1)
    if entry in {'pending_successor','accepted_successor'}:c.write(path,permit)
    if entry=='accepted_successor':
        attempts.append(origin/'continuations/002')
        monkeypatch.setattr(c,'read_job',lambda *_args,**_kw:pytest.fail('Collection reopened job for a new admission'))
    monkeypatch.setattr(c,'write',lambda *a,**kw:writes.append((a,kw)))
    kwargs=dict(max_tokens=10,max_seconds=10,authorization_note='Explicit author',
        wait_fn=lambda *_:'collected exact accepted attempt')
    if entry=='start':call=author_closeout.start
    else:
        call=author_closeout.start_successor
        kwargs['authorization_statement']='Original authorization'
    if entry=='accepted_successor':
        assert call(root,1,**kwargs)=='collected exact accepted attempt'
    else:
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
            call(root,1,**kwargs)
    assert launches==writes==transitions==[]
    assert path.exists()==(entry in {'pending_successor','accepted_successor'})
    assert not (origin/'continuations/002/native-intent.json').exists()
