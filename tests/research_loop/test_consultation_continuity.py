"""Same-session consultation transport binds original and successor separately."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import backends, continuation, contracts as c, native
from scidiscovery.research_loop import native_app_server


PROFILE=dict(model='explicit-worker',reasoning_effort='high',service_tier='priority')


def original(tmp_path):
    root=tmp_path/'instance';home=tmp_path/'native-home'
    record=root/'native-evidence/001';record.mkdir(parents=True,exist_ok=True)
    advisor=root/'native-evidence/002';advisor.mkdir(parents=True,exist_ok=True)
    source=c.workspace(root,1);target=c.workspace(root,3)
    source.mkdir(parents=True,exist_ok=True);target.mkdir(parents=True,exist_ok=True)
    (root/'jobs').mkdir(exist_ok=True)
    for step,role in [(1,'W'),(2,'A')]:
        path=root/'jobs'/f'{step:03d}.json'
        if not path.exists():c.write(path,dict(step=step,role=role))
    transcript=home/'sessions/original.jsonl';transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b'opaque original native transcript\n')
    stat=transcript.stat()
    session=dict(source='native_metadata_hooks',thread_id='original-worker',home=str(home),
        workspace=str(source),path=str(transcript),identity=[stat.st_dev,stat.st_ino],offset=stat.st_size)
    raw=record/'science-output.json';raw.write_text('{}')
    raw_ref=c.file_ref(raw)
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs/001.json'),native_profile=PROFILE))
    state=dict(coverage='live',windows_started=3,reason=None,
        cursor=dict(thread_id='original-worker',compactions=2,
            terminal_tokens=dict(input_tokens=40,cached_input_tokens=2,output_tokens=8)))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,terminal_observed=True,
        cleanup='observed_group_cleaned',thread_id='original-worker',native_backend='codex',raw_ref=raw_ref,
        native_thread_event=dict(type='thread.started',thread_id='original-worker'),
        native_identity=dict(home=str(home),session=session),metering=dict(context_windows=state)))
    c.write(record/'result-identity.json',dict(job_ref=c.record_ref(root/'jobs/001.json'),raw_ref=raw_ref))
    c.write(advisor/'result-identity.json',dict(job_ref=c.record_ref(root/'jobs/002.json')))
    binding=dict(version=1,requester_step=1,advice_step=2,
        requester_job=c.record_ref(root/'jobs/001.json'),advice_job=c.record_ref(root/'jobs/002.json'),
        requester_seal=c.record_ref(record/'result-identity.json'),
        advice_seal=c.record_ref(advisor/'result-identity.json'),
        requester_native=c.record_ref(record/'native-intent.json'))
    job=dict(step=3,role='W',worker_continuity_version=1,worker_continuation=binding,
        direct_refs=[dict(path=f'inputs/parents/{step:03d}/conclusion.json') for step in (1,2)])
    settings=dict(native_backend='codex',native_launcher_argv=['codex'],
        native_options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False),
        resume_policy=dict(output_only=True,native_home=str(home)))
    return root,job,settings,session,state


@pytest.mark.parametrize('version',[1,2])
def test_supported_backend_resumes_original_thread_with_validated_successor_workspace(tmp_path,version):
    root,job,settings,session,state=original(tmp_path)
    job['worker_continuity_version']=version
    backend=backends.selected(settings)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    assert plan['worker_continuation']['mode']=='resume_requested'
    assert plan['session']==session and plan['worker_context_state']==state
    work=c.workspace(root,3)
    args=backend.launch(PROFILE,work,root/'pending.json',root/'schema.json','Current W instructions')
    args,_=backend.resume(args,PROFILE,work,root/'pending.json',root/'schema.json',plan['session'])
    declaration=native_app_server.invocation(args)
    assert declaration['resumed']=='original-worker' and declaration['cwd']==str(work)
    assert declaration['model']==PROFILE['model']
    meter=backend.meter(Path(session['home']),work,session=plan['session'],context_state=state)
    observation=backend.snapshot_observation(meter)
    assert observation['context_windows']['windows_started']==3
    assert observation['baseline_tokens']==state['cursor']['terminal_tokens']
    assert Path(session['path']).read_bytes()==b'opaque original native transcript\n'


def _review_parents(root, *, reviewed=1, action='resume_research', a_origin=False):
    def facts(step,role,**extra):
        return dict(job=dict(step=step,role=role,research_strategy_version=3,**extra),
            payload=dict(stage_intent='decision') if role=='W' else dict(next_action=action),
            seal=dict(job_ref=dict(path=str(root/'jobs'/f'{step:03d}.json')),
                raw_ref=dict(path=str(root/'native-evidence'/f'{step:03d}'/'science-output.json'))))
    parents={1:facts(1,'W'),3:facts(3,'W')}
    if a_origin:
        parents[2]=facts(2,'A',direct_refs=[dict(path='inputs/parents/001/conclusion.json')])
        parents[2]['payload']=dict(next_action='finish')
        reviewed=2
    parents[4]=facts(4,'A',evidence_return=dict(kind='delivery_review',step=reviewed,corrections_used=0),
        direct_refs=[dict(path=f'inputs/parents/{step:03d}/conclusion.json') for step in (1,2,3) if step in parents])
    job=dict(step=5,role='W',worker_continuity_version=2,research_strategy_version=3,
        direct_refs=[dict(path=f'inputs/parents/{step:03d}/conclusion.json') for step in parents])
    if action=='continue_w':
        job['evidence_return']=dict(kind='delivery_correction',step=4,corrections_used=1)
    return job,parents


@pytest.mark.parametrize('action',['resume_research','continue_w'])
@pytest.mark.parametrize('a_origin',[False,True])
def test_v2_delivery_return_selects_exact_reviewed_worker_not_newer_parent(tmp_path,action,a_origin):
    job,parents=_review_parents(tmp_path,action=action,a_origin=a_origin)
    binding=continuation.consultation_binding(tmp_path,job,parents=parents)
    assert binding['version']==1
    assert (binding['requester_step'],binding['advice_step'])==(1,4)
    assert binding['requester_job']==parents[1]['seal']['job_ref']
    assert binding['advice_job']==parents[4]['seal']['job_ref']
    assert binding['requester_native']==dict(path=str(tmp_path/'native-evidence/001/native-intent.json'))


def test_v2_preserves_ordinary_advice_requester_selection_and_receipt(tmp_path):
    job,parents=_review_parents(tmp_path)
    parents[4]['job'].pop('evidence_return')
    parents[4]['payload']['next_action']='continue_w'
    job['worker_continuity_version']=1
    historical=continuation.consultation_binding(tmp_path,job,parents=parents)
    job['worker_continuity_version']=2
    current=continuation.consultation_binding(tmp_path,job,parents=parents)
    assert current==historical
    assert (current['requester_step'],current['advice_step'])==(3,4)


def test_v2_research_return_does_not_inherit_an_unrelated_return_scope(tmp_path):
    job,parents=_review_parents(tmp_path)
    job['evidence_return']=dict(role='W',step=1)
    assert continuation.consultation_binding(tmp_path,job,parents=parents) is None


@pytest.mark.parametrize('action',['resume_research','continue_w'])
def test_ambiguous_a_origin_return_uses_fresh_context_without_guessing(tmp_path,action):
    job,parents=_review_parents(tmp_path,action=action,a_origin=True)
    parents[2]['job']['direct_refs'].append(dict(path='inputs/parents/003/conclusion.json'))
    assert continuation.consultation_binding(tmp_path,job,parents=parents) is None


def test_a_origin_with_unloaded_direct_parent_does_not_guess_author(tmp_path):
    job,parents=_review_parents(tmp_path,a_origin=True)
    parents[2]['job']['direct_refs'].append(dict(path='inputs/parents/003/conclusion.json'))
    parents.pop(3)
    assert continuation.consultation_binding(tmp_path,job,parents=parents) is None


@pytest.mark.parametrize('change',['missing_reviewed','foreign_direct_source','consumed_correction'])
def test_v2_review_return_rejects_changed_review_scope(tmp_path,change):
    job,parents=_review_parents(tmp_path,action='continue_w')
    if change=='missing_reviewed':parents.pop(1)
    if change=='foreign_direct_source':parents[4]['job']['direct_refs']=[dict(path='inputs/parents/003/conclusion.json')]
    if change=='consumed_correction':parents[4]['job']['evidence_return']['corrections_used']=1
    if change in {'missing_reviewed','consumed_correction'}:
        assert continuation.consultation_binding(tmp_path,job,parents=parents) is None
    else:
        with pytest.raises(ValueError):continuation.consultation_binding(tmp_path,job,parents=parents)


@pytest.mark.parametrize('action',['resume_research','continue_w'])
def test_v2_delivery_return_uses_existing_launch_and_accepted_intent_owner(tmp_path,monkeypatch,action):
    root,job,settings,session,state=original(tmp_path)
    job['worker_continuity_version']=2
    job['research_strategy_version']=3
    if action=='continue_w':job['evidence_return']=dict(kind='delivery_correction',step=2,corrections_used=1)
    parents={1:dict(job=dict(step=1,role='W',research_strategy_version=3),
        payload=dict(stage_intent='decision'),seal=c.read(root/'native-evidence/001/result-identity.json')),
        2:dict(job=dict(step=2,role='A',research_strategy_version=3,
            evidence_return=dict(kind='delivery_review',step=1,corrections_used=0),
            direct_refs=[dict(path='inputs/parents/001/conclusion.json')]),
            payload=dict(next_action=action),seal=c.read(root/'native-evidence/002/result-identity.json'))}
    job['worker_continuation']=continuation.consultation_binding(root,job,parents=parents)
    backend=backends.selected(settings)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    assert plan['worker_continuation']==dict(version=1,requester_step=1,advice_step=2,
        mode='resume_requested',fallback_reason=None)
    with monkeypatch.context() as accepted:
        def forbidden(*args,**kwargs):raise AssertionError('Accepted intent reopened its source')
        accepted.setattr(c,'read',forbidden)
        consumed=continuation.consultation_intent(job,plan,settings=settings,backend=backend)
    assert consumed['session']==session and consumed['worker_context_state']==state
    path=root/'native-evidence/001/result-identity.json';seal=c.read(path)
    seal['job_ref']=c.record_ref(root/'jobs/002.json');c.write(path,seal)
    with pytest.raises(ValueError):
        continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)


@pytest.mark.parametrize('change,reason',[
    ('protocol','consultation_resume_unsupported_backend'),
    ('home','consultation_resume_shared_home_unavailable'),
    ('profile','consultation_resume_profile_changed'),
    ('missing_session','consultation_resume_session_unavailable'),
    ('inherited','consultation_resume_inherited_source'),
    ('rotation','consultation_resume_context_rotation_required'),
])
def test_unsupported_or_unavailable_resume_explicitly_uses_new_context(tmp_path,change,reason):
    root,job,settings,session,state=original(tmp_path)
    profile=PROFILE
    if change=='protocol':settings=dict(settings,native_backend='protocol')
    if change=='home':settings=dict(settings,resume_policy={})
    if change=='profile':profile=dict(PROFILE,model='another-explicit-model')
    if change=='inherited':job['worker_continuation']['requester_job']=dict(path='/retained-original/jobs/001.json')
    if change=='rotation':
        path=root/'native-evidence/001/result-identity.json';seal=c.read(path)
        seal['control_outcome']=dict(stage_end_reason='worker_context_review_due');c.write(path,seal)
    if change=='missing_session':
        path=root/'native-evidence/001/native-outcome.json';outcome=c.read(path)
        outcome['native_identity'].pop('session');c.write(path,outcome)
    plan=continuation.consultation_launch(root,job,settings=settings,
        backend=backends.selected(settings),profile=profile)
    assert plan['context_mode']=='new_context' and 'session' not in plan
    assert plan['worker_continuation']==dict(version=1,requester_step=1,advice_step=2,
        mode='new_context',fallback_reason=reason)


@pytest.mark.parametrize('change',['thread','workspace','cancelled'])
def test_changed_original_or_cancelled_source_does_not_launch_fresh_replay(tmp_path,change):
    root,job,settings,session,state=original(tmp_path)
    path=root/'native-evidence/001/native-outcome.json';outcome=c.read(path)
    if change=='cancelled':outcome['stop_reason']='cancelled'
    else:
        binding=outcome['native_identity']['session']
        if change=='thread':binding['thread_id']='foreign-worker'
        if change=='workspace':binding['workspace']=str(c.workspace(root,2))
    c.write(path,outcome)
    with pytest.raises(ValueError):
        continuation.consultation_launch(root,job,settings=settings,
            backend=backends.selected(settings),profile=PROFILE)


@pytest.mark.parametrize('invalid',[None,'cancelled','raw_binding'])
def test_provider_change_retains_known_source_and_never_uses_target_session_validation(
        tmp_path,monkeypatch,invalid):
    root,job,settings,session,state=original(tmp_path)
    path=root/'native-evidence/001/native-outcome.json';outcome=c.read(path)
    outcome['native_backend']='protocol'
    if invalid=='cancelled':outcome['stop_reason']='cancelled'
    if invalid=='raw_binding':outcome['raw_ref']=dict(outcome['raw_ref'],size_bytes=999)
    c.write(path,outcome);retained=path.read_bytes()
    backend=backends.selected(settings)
    def forbidden(*args,**kwargs):raise AssertionError('Target provider reinterpreted the source original')
    monkeypatch.setattr(backends.Codex,'terminal_reconciliation_candidate',staticmethod(forbidden))
    monkeypatch.setattr(backend,'validate_resume_session',forbidden)
    if invalid:
        with pytest.raises(continuation.ResumeUnavailable):
            continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    else:
        plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
        assert plan['context_mode']=='new_context' and 'session' not in plan
        assert plan['worker_continuation']['fallback_reason']=='consultation_resume_backend_changed'
    assert path.read_bytes()==retained


def test_legal_provider_revision_binds_only_successor_and_uses_explicit_fresh_context(tmp_path,monkeypatch):
    from scidiscovery.research_loop import configuration_updates as updates, controller
    from test_history_handoff import finish
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Retain W evidence across ordinary advice.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['never-launched'],native_backend='protocol',
        max_tokens=10000,max_seconds=120,max_steps=8,search_policy=None,
        model=PROFILE['model'],reasoning_effort=PROFILE['reasoning_effort'],service_tier=PROFILE['service_tier'],
        experiment_mode='external')
    original_write=c.write
    def source_receipts(path,value):
        if Path(path)==root/'native-evidence/001/native-intent.json':
            value=dict(value,native_profile=PROFILE)
        if Path(path)==root/'native-evidence/001/native-outcome.json':
            value=dict(value,native_backend='protocol',terminal_observed=True,cleanup='observed_group_cleaned')
        if Path(path)==root/'native-evidence/002/science-output.json':
            value=dict(value,scientific_result='No material reasoning issue is identified in this synthetic advice; W judges its response.',
                decision_request=None)
        return original_write(path,value)
    with monkeypatch.context() as authored:
        authored.setattr(c,'write',source_receipts)
        first,_,_=finish(root,1,'W',[],stage_intent='handoff')
        second,_,_=finish(root,2,'A',[1],action='continue_w')
    originals=[root/'settings.json',root/'jobs/001.json',root/'jobs/002.json']
    originals.extend(root/'native-evidence'/f'{step:03d}'/name for step in (1,2)
        for name in ('native-intent.json','native-outcome.json','science-output.json','result-identity.json'))
    frozen={path:path.read_bytes() for path in originals}
    binary=tmp_path/'codex';binary.write_text('#!/bin/sh\nexit 99\n');binary.chmod(0o755)
    state=updates.status(root);document=state['configuration']
    document['agent'].update(backend='codex',launcher=[str(binary)])
    document['permissions']=dict(workspace='workspace-write',network=False,web='disabled',subagents=False)
    saved=updates.submit(root,document,expected_revision=state['revision'])
    revision,selected,_=updates.bind_new_job_facts(root,3,base=c.settings(root))
    assert saved['status']=='configuration_saved' and revision['revision']==1
    assert updates.for_job(root,first)['native_backend']=='protocol'
    assert updates.for_job(root,second)['native_backend']=='protocol'
    assert selected['native_backend']=='codex'
    assert backends.selected(selected).recovery_capability('consultation_resume')['status']=='supported'
    job=dict(step=3,role='W',worker_continuity_version=1,configuration_revision=revision,
        direct_refs=[dict(path=f'inputs/parents/{step:03d}/conclusion.json') for step in (1,2)])
    facts={step:dict(job=source,seal=c.read(root/'native-evidence'/f'{step:03d}'/'result-identity.json'),
        payload=c.read(root/'native-evidence'/f'{step:03d}'/'science-output.json'))
        for step,source in [(1,first),(2,second)]}
    job['worker_continuation']=continuation.consultation_binding(root,job,parents=facts)
    plan=continuation.consultation_launch(root,job,settings=selected,
        backend=backends.selected(selected),profile=PROFILE)
    assert plan['context_mode']=='new_context' and 'session' not in plan
    assert plan['worker_continuation']['fallback_reason']=='consultation_resume_backend_changed'
    assert all(path.read_bytes()==data for path,data in frozen.items())


@pytest.mark.parametrize('resumed,verified,expected',[
    (True,True,'same_session'),(True,False,'resume_unconfirmed'),(False,False,'resume_unconfirmed')])
def test_resume_request_is_not_reported_as_observed_continuity(resumed,verified,expected):
    planned=dict(version=1,requester_step=1,advice_step=2,mode='resume_requested',fallback_reason=None)
    assert continuation.consultation_outcome(planned,resumed=resumed,verified=verified)['mode']==expected
    assert planned['mode']=='resume_requested'


def _failed_optional_advice(tmp_path,role,*,unknown_cost=False,diagnostic_state=None,missing_report=False):
    from unittest.mock import patch
    from scidiscovery.research_loop import accepted_budget,budget,controller
    from test_history_handoff import finish
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Continue W after unavailable optional advice.')
    root=tmp_path/'instance'
    settings=controller.prepare(root,objective,public,['never-launched'],native_backend='protocol',
        max_tokens=10000,max_seconds=120,max_steps=8,search_policy=None,
        node_budget_policy={name:dict(max_observed_tokens=1000,max_seconds=30.) for name in 'HWAE'},
        model=PROFILE['model'],reasoning_effort=PROFILE['reasoning_effort'],experiment_mode='external')
    original_write=c.write
    def question(path,value):
        if Path(path)==root/'native-evidence/001/science-output.json':
            value=dict(value,consultation_question='Which retained evidence resolves the explicit W uncertainty?')
        return original_write(path,value)
    with patch.object(c,'write',question):
        finish(root,1,'W',[],stage_intent={'H':'revise_h','A':'review','E':'extract'}[role])
    worker=c.read(root/'native-evidence/001/result.json')
    job=c.build_job(root,2,role,[1],evidence_return=dict(role='W',step=1))
    record=root/'native-evidence/002'
    intent=dict(step=2,task_ref=c.record_ref(root/'jobs/002.json'),
        budget_slice=budget.accept_node(root,job,final_report=None))
    accepted_budget.accept_native(root,2,record,intent)
    outcome=dict(native_started=True,terminal_observed=False,returncode=1,
        cleanup='observed_group_cleaned',stop_reason='native_failure_event')
    if missing_report:
        outcome.update(terminal_observed=True,returncode=0,output_status='missing',stop_reason=None)
    if diagnostic_state is not None:
        outcome['technical_diagnostic']=dict(phase='turn_completion',code='native_execution_stopped',
            original_call_state=diagnostic_state,thread_bound=True,turn_bound=True)
    c.write(record/'native-outcome.json',outcome)
    accepted_budget.accept_terminal(root,2,record,
        meter=None if unknown_cost else dict(input_tokens=11,cached_input_tokens=0,output_tokens=3),unknown=unknown_cost)
    return root,settings,job,record,worker


def _optional_close_facts(root,record):
    from scidiscovery.research_loop import accepted_budget,budget,execution
    outcome=c.native_outcome(record)
    try:
        proof=continuation._owner_interruption_proof(record,execution.identity(root,2,0),
            outcome,budget.clock_stamp())
    except continuation.ResumeUnavailable:
        proof=None
    return dict(outcome=outcome,source_facts=dict(head=accepted_budget.read(root),
        intent=c.read(record/'native-intent.json'),attempt=0,source_verified=True,stopped_writer=proof,
        schedule=dict(status='stopped',source_attempt=0,
            source_intent_ref=c.record_ref(record/'native-intent.json'),
            task_ref=c.record_ref(root/'jobs/002.json'),limitation='automatic_recovery_attempt_limit',
            retry_count=4,continue_count=4,service_wait_seconds=915.)))


@pytest.mark.parametrize('role,crash_before_route_cache,missing_report', [
    ('H', True, False),
    ('A', True, True),
    ('E', False, True),
    ('A', False, False),
])
def test_unavailable_optional_advice_returns_w_across_gap_and_cold_retry(
        tmp_path,monkeypatch,role,crash_before_route_cache,missing_report):
    from scidiscovery.research_loop import accepted_budget,controller
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,role,missing_report=missing_report)
    before=accepted_budget.read(root)
    frozen={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        root/'native-evidence/001/result-identity.json',root/'native-evidence/001/result.json')}
    decision=dict(action='stop',reason='automatic_recovery_attempt_limit',source_attempt=0,
        counters=dict(retries=4,continues=4,wait_seconds=915.))
    cache=root/'host-history/controller-route.json'
    if crash_before_route_cache:
        original_write=c.write
        def crash(path,value):
            if Path(path)==cache:raise OSError('simulated crash after accepted control close')
            return original_write(path,value)
        with monkeypatch.context() as interrupted:
            interrupted.setattr(c,'write',crash)
            with pytest.raises(OSError,match='simulated crash'):
                controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
                    reason=decision['reason'])
    else:
        assert controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
            reason=decision['reason'])
    closed=accepted_budget.read(root)
    receipt=accepted_budget.unavailable_consultation(root,head=closed)
    assert closed.current_job['status']=='unavailable' and receipt['route']['next_step']==3
    assert controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
        reason=decision['reason'])
    assert accepted_budget.read(root)['seq']==closed['seq']
    for field in ('usage','role_usage','prepared_count','dispatch_count','continuation_count','prefix','search'):
        assert closed[field]==before[field]
    assert receipt['counters']==decision['counters']
    if missing_report:
        assert receipt['failed_outcome']==dict(native_started=True,terminal_observed=True,
            cleanup='observed_group_cleaned',stop_reason=None,returncode=0,output_status='missing')
    else:
        assert set(receipt['failed_outcome'])=={'native_started','terminal_observed','cleanup','stop_reason'}
    calls=[]
    def hold(root,step,**kwargs):
        calls.append(step)
        raise RuntimeError('Test stops before any native invocation')
    monkeypatch.setattr(controller,'_native_call',hold)
    controller.run(root)
    controller.run(root)
    successor=c.read(root/'jobs/003.json')
    assert calls==[3,3]
    assert successor['role']=='W' and [ref['path'] for ref in successor['direct_refs']]==[
        'inputs/parents/001/conclusion.json']
    assert successor.get('worker_continuation') is None
    after=accepted_budget.read(root)
    assert after['prepared_count']==before['prepared_count']+1
    assert after['dispatch_count']==before['dispatch_count']
    assert after['usage']==before['usage'] and after['prefix']==before['prefix']
    assert all(path.read_bytes()==value for path,value in frozen.items())
    assert not (record/'result-identity.json').exists()
    assert not (record/'science-output.json').exists()
    assert not (record/'result.json').exists()


def test_unavailable_advice_returns_w_with_unresolved_effect_without_forging_advice(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget,controller
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,'H')
    before=accepted_budget.read(root)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        root/'native-evidence/001/result-identity.json')}
    monkeypatch.setattr(controller.budget,'execution_blocked',lambda root,**kwargs:True)
    assert not controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
        reason='automatic_recovery_cleanup_unknown')
    assert accepted_budget.read(root).current_job['status']=='terminal'
    assert not (record/'consultation-unavailable.json').exists()
    assert controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
        reason='automatic_recovery_attempt_limit')
    closed=accepted_budget.read(root)
    assert closed.current_job['status']=='unavailable'
    assert closed['usage']==before['usage'] and closed['role_usage']==before['role_usage']
    for field in ('active_audit','unresolved_actions','delivery_preparation'):
        assert closed[field]==before[field]
    launches=[]
    def hold(root,step,**kwargs):
        launches.append(step)
        raise RuntimeError('Fixture stops at the next W; no external effect is replayed')
    monkeypatch.setattr(controller,'_native_call',hold)
    result=controller.run(root)
    assert launches==[3] and result['next_role']=='W'
    assert c.read(root/'jobs/003.json')['role']=='W'
    assert all(path.read_bytes()==value for path,value in originals.items())
    assert not (record/'result-identity.json').exists() and not (record/'science-output.json').exists()


def test_unavailable_advice_retains_unknown_native_cost_as_lower_bound(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget,controller
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,'H',unknown_cost=True)
    before=accepted_budget.read(root)
    assert controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
        reason='automatic_recovery_attempt_limit')
    after=accepted_budget.read(root)
    assert after['usage']==before['usage'] and after['usage']['unknown_count']>=1
    assert after['role_usage']==before['role_usage']
    usage=accepted_budget.usage(root,head=after)
    assert 2 in usage['unknown_steps'] and usage['blocking_unknown_steps']==[]


def test_exhausted_advice_with_live_bridge_group_cannot_close_or_dispatch_w(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget,budget,controller,execution,runtime
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,'H')
    binding=execution.identity(root,2,0)
    c.write(record/'bridge-process.json',dict(task_ref=binding,boot_id=budget.clock_stamp()['boot_id'],
        pid=2_000_000_000,start_ticks=1,pgid=2_000_000_000,sid=2_000_000_000,ppid=1))
    before=accepted_budget.read(root)
    frozen={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        record/'bridge-process.json')}
    probes=[]
    def live(receipts,actual_binding,*,current_boot):
        assert actual_binding==binding and 'bridge-process.json' in receipts
        probes.append(receipts)
        return dict(status='running',reason='original_process_group_live')
    monkeypatch.setattr(runtime,'probe_owned_processes',live)
    assert not controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,**_optional_close_facts(root,record),
        reason='automatic_recovery_attempt_limit')
    after=accepted_budget.read(root)
    assert probes and after['seq']==before['seq'] and after['usage']==before['usage']
    assert after.current_job['status']=='terminal'
    assert all(path.read_bytes()==value for path,value in frozen.items())
    assert not (record/'consultation-unavailable.json').exists()
    assert not (root/'jobs/003.json').exists()


@pytest.mark.parametrize('role,diagnostic_state,missing_report', [
    ('H', None, False),
    ('A', None, True),
    ('E', 'terminal', True),
    ('A', 'terminal', False),
])
def test_exhausted_advice_routes_to_w_in_same_controller_run(
        tmp_path,monkeypatch,role,diagnostic_state,missing_report):
    """Real accepted routing uses provider stubs and explicit owner facts."""
    from scidiscovery.research_loop import accepted_budget,controller
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,role,
        diagnostic_state=diagnostic_state,missing_report=missing_report)
    before=accepted_budget.read(root)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        root/'native-evidence/001/result-identity.json',root/'native-evidence/001/result.json')}
    stopped=dict(phase='native_failure',stage='technical_pause',reason='automatic_recovery_attempt_limit',
        pending_step=2,pending_role=role,repair_scope='worker_attempt',supported_actions=[])
    def owner(root,job,record,outcome):
        return stopped,_optional_close_facts(root,record)['source_facts']
    native_call=controller._native_call
    if missing_report:
        source_outcome=c.native_outcome(record)
        inventory=c.CurrentInventory(root,job,record,0,[],{},native_outcome=source_outcome,
            policy=dict(settings,resume_policy=dict(settings.get('resume_policy') or {},output_repair=True)))
        decisions=[]
        decision=dict(action='stop',reason=stopped['reason'],source_record=str(record))
        def exhausted(*args,inventory,**kwargs):
            assert inventory.native_outcome==source_outcome
            assert native.native_recovery.completed_report_missing(inventory.native_outcome)
            assert inventory.policy['resume_policy']['output_repair'] is True
            decisions.append(inventory)
            return decision
        monkeypatch.setattr(c,'accept_current_inventory',lambda *_:inventory)
        monkeypatch.setattr(native.runtime,'node_state',lambda *_:'terminal')
        monkeypatch.setattr(continuation,'automatic_decision',exhausted)
        def no_repair(*args,**kwargs):
            pytest.fail('Exhausted optional advice must return to W before output repair')
        monkeypatch.setattr(continuation,'seal_or_repair',no_repair)
        monkeypatch.setattr(controller,'_recovery_state',lambda *args:
            (record/'automatic-recovery.json',dict(_optional_close_facts(root,record)['source_facts']['schedule'])))
    calls=[]
    def provider(root,step,**kwargs):
        calls.append(step)
        if step==2:
            if missing_report:return native_call(root,step)
            raise controller._AutomaticRecoveryUnavailable('automatic_recovery_attempt_limit')
        assert step==3
        raise RuntimeError('Provider stub stops after W admission')
    monkeypatch.setattr(continuation,'technical_stop_facts',owner)
    monkeypatch.setattr(controller,'_native_call',provider)
    result=controller.run(root)
    assert calls==[2,3] and result['next_role']=='W'
    assert c.read(root/'jobs/003.json')['role']=='W'
    assert (record/'consultation-unavailable.json').exists()
    assert not (record/'result-identity.json').exists()
    if missing_report:
        assert decisions==[inventory,inventory]
        assert c.read(record/'automatic-recovery.json')['limitation']==stopped['reason']
        assert c.read(record/'native-outcome.json')['terminal_observed'] is True
    after=accepted_budget.read(root)
    for field in ('usage','role_usage','dispatch_count','continuation_count','prefix','search'):
        assert after[field]==before[field]
    assert all(path.read_bytes()==value for path,value in originals.items())


@pytest.mark.parametrize('role',['H','A','E'])
@pytest.mark.parametrize('diagnostic_state',['unknown','not_submitted'])
def test_exhausted_advice_without_terminal_call_proof_keeps_technical_pause(
        tmp_path,monkeypatch,role,diagnostic_state):
    from scidiscovery.research_loop import accepted_budget,controller
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,role,
        unknown_cost=True,diagnostic_state=diagnostic_state)
    before=accepted_budget.read(root)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        root/'native-evidence/001/result-identity.json')}
    stopped=dict(phase='native_failure',stage='technical_pause',reason='automatic_recovery_attempt_limit',
        pending_step=2,pending_role=role,repair_scope='worker_attempt',supported_actions=[])
    def owner(root,job,record,outcome):
        return stopped,_optional_close_facts(root,record)['source_facts']
    calls=[]
    def provider(root,step,**kwargs):
        calls.append(step)
        raise controller._AutomaticRecoveryUnavailable(stopped['reason'])
    monkeypatch.setattr(continuation,'technical_stop_facts',owner)
    monkeypatch.setattr(controller,'_native_call',provider)
    for _ in range(2):
        result=controller.run(root)
        assert result['status']=='technical_pause' and result['pending_role']==role
        assert result['technical_diagnostic']['original_call_state']==diagnostic_state
    after=accepted_budget.read(root)
    assert calls==[2,2] and after['usage']==before['usage'] and after['role_usage']==before['role_usage']
    assert after.current_job['status']=='terminal'
    assert not (root/'jobs/003.json').exists() and not (record/'consultation-unavailable.json').exists()
    assert all(path.read_bytes()==value for path,value in originals.items())


@pytest.mark.parametrize('role',['H','A','E'])
@pytest.mark.parametrize('schedule_reason',['provider_quota_exhausted','automatic_recovery_attempt_limit'])
def test_quota_advice_cannot_return_to_w_even_with_legacy_exhausted_schedule(
        tmp_path,monkeypatch,role,schedule_reason):
    from scidiscovery.research_loop import accepted_budget,controller,native_recovery
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,role,
        unknown_cost=True,diagnostic_state='terminal')
    value=c.read(record/'native-outcome.json')
    value['native_failure']=native_recovery.classify(dict(type='turn.failed',code='usage_limit_exceeded'))
    c.write(record/'native-outcome.json',value)
    before=accepted_budget.read(root)
    originals={path:path.read_bytes() for path in (record/'native-intent.json',record/'native-outcome.json',
        root/'native-evidence/001/result-identity.json')}
    facts=_optional_close_facts(root,record)
    facts['source_facts']['schedule']['limitation']=schedule_reason
    assert not controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,
        **facts,reason=schedule_reason)
    stopped=continuation.technical_stop_from_facts(job,value,intent=facts['source_facts']['intent'],
        native_intent_ref=c.record_ref(record/'native-intent.json'),recovery_reason=schedule_reason)
    calls=[]
    def provider(root,step,**kwargs):
        calls.append(step)
        raise controller._AutomaticRecoveryUnavailable(schedule_reason)
    monkeypatch.setattr(continuation,'technical_stop_facts',lambda *args:(stopped,facts['source_facts']))
    monkeypatch.setattr(controller,'_native_call',provider)
    for _ in range(2):
        result=controller.run(root)
        assert result['status']=='technical_pause' and result['reason']=='provider_quota_exhausted'
    after=accepted_budget.read(root)
    assert calls==[2,2] and after.current_job['status']=='terminal'
    assert after['usage']==before['usage'] and after['role_usage']==before['role_usage']
    assert after['usage']['unknown_count']>=1
    assert not (root/'jobs/003.json').exists() and not (record/'consultation-unavailable.json').exists()
    assert all(path.read_bytes()==raw for path,raw in originals.items())


def test_unknown_advice_and_missing_usage_still_return_to_w_without_replay(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget,controller,native_recovery
    root,settings,job,record,worker=_failed_optional_advice(tmp_path,'H',unknown_cost=True)
    value=c.read(record/'native-outcome.json')
    value['native_failure']=native_recovery.classify(dict(type='turn.failed',
        message='Original native stream ended without a public provider code.'))
    c.write(record/'native-outcome.json',value)
    before=accepted_budget.read(root);original=(record/'native-outcome.json').read_bytes()
    assert controller._unavailable_consultation_route(root,settings,1,worker,job=job,record=record,
        **_optional_close_facts(root,record),reason='automatic_recovery_attempt_limit')
    after=accepted_budget.read(root)
    assert after.current_job['status']=='unavailable' and after['usage']==before['usage']
    assert after['usage']['unknown_count']>=1 and (record/'native-outcome.json').read_bytes()==original
    assert c.read(root/'host-history/controller-route.json')['route']['role']=='W'


@pytest.mark.parametrize('purpose,role,action,expected',[
    ('worker_consultation','H','wait',True),('worker_consultation','A','wait',True),
    ('worker_consultation','E',None,True),
    (None,'A','continue_w',True),(None,'A','finish',False),('closeout','A','continue_w',False)])
def test_only_ordinary_advice_binds_the_exact_requester(tmp_path,purpose,role,action,expected):
    root,job,settings,session,state=original(tmp_path)
    consultant=dict(step=2,role=role,purpose=purpose,
        direct_refs=[dict(path='inputs/parents/001/conclusion.json')])
    if purpose=='worker_consultation':consultant['evidence_return']=dict(role='W',step=1)
    payload={} if action is None else dict(next_action=action)
    facts={1:dict(job=dict(step=1,role='W'),seal=c.read(root/'native-evidence/001/result-identity.json')),
        2:dict(job=consultant,payload=payload,
            seal=c.read(root/'native-evidence/002/result-identity.json'))}
    bound=continuation.consultation_binding(root,job,parents=facts)
    assert (bound is not None)==expected
    if expected:assert bound==job['worker_continuation']


def delta_worker(step, *, statements=(), correction=False, options=()):
    from scidiscovery.research_loop import guidance
    job=dict(role='W',step=step,handoff_protocol=c.HANDOFF_PROTOCOL,worker_view_version=1,
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'],scientific_response_fields=[],
        global_materials=[dict(path='inputs/global/objective.md')],goal_text='Retain the exact objective.',
        global_update_texts=[],user_guidance=list(statements),search={},
        history=dict(view=dict(implementation_options=[dict(id=identity) for identity in options])))
    if correction:job['evidence_return']=dict(kind='delivery_correction',step=step-1,corrections_used=1)
    job['role_purpose_instruction']=guidance.role_contract(job)
    return job


def delta_guidance(identity, *, text='Exact user advice.', scope='research', revision=1, kind='advice'):
    return dict(guidance_id=identity*32,revision=revision,text=text,scope=scope,kind=kind,
        target='global',effective_step=1)


def render_delta(job, requester, *, received=(), intent=None, binding=True, response=True):
    intent=intent or dict(context_mode='same_context',worker_continuation=dict(
        mode='resume_requested',requester_step=requester['step'],advice_step=job['step']-1))
    return native.render_scientific_request(job,dict(c.response_instructions(job)),intent,
        backend_name='codex',instruction_transport='developer',requester_job=requester,
        delivered_guidance=received,execution_binding_unchanged=binding,response_rules_delivered=response)


def test_same_thread_worker_rules_reuse_static_stage_and_field_menu_with_new_ids():
    first=delta_worker(1,options=['I-old']);third=delta_worker(3,options=['I-new'])
    prompt,instruction,schema=render_delta(third,first)
    assert '"mechanism_identity":' in prompt and 'w003.' in prompt
    assert '"implementation_navigation":' in prompt and 'I-new' in prompt
    assert '"stage_response":' not in prompt and '"role_contract":' not in prompt
    assert backends.renderer('codex').response_guidance(schema) not in prompt
    assert 'Task updates:' not in prompt
    assert c.response_instructions(first)['stage_response']==c.response_instructions(third)['stage_response']
    assert c.response_instructions(first)['implementation_navigation']!=c.response_instructions(third)['implementation_navigation']


@pytest.mark.parametrize('before,after',[(False,True),(True,False)])
def test_same_thread_scope_transition_refreshes_full_rules_and_schema(before,after):
    prompt,_,schema=render_delta(delta_worker(5,correction=after),delta_worker(3,correction=before))
    assert '"stage_response":' in prompt and '"role_contract":' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert schema['properties']['stage_intent']['enum']==(
        ['continue','handoff','decision'] if after
        else ['continue','handoff','revise_h','review','extract','decision'])


@pytest.mark.parametrize('remaining',[[],['a']])
def test_same_thread_guidance_revocations_are_explicit_and_retained_text_is_not_repeated(remaining):
    rows=[delta_guidance('a',text='Research advice A.'),delta_guidance('b',text='Research advice B.')]
    first=delta_worker(1,statements=rows)
    third=delta_worker(3,statements=[row for row in rows if row['guidance_id'][0] in remaining])
    updates=native._same_thread_updates(third,first,[])
    assert [row['guidance_id'][0] for row in updates['user_guidance']['expired']]==[
        identity for identity in 'ab' if identity not in remaining]
    assert updates['user_guidance']['statements']==[]
    assert native._same_thread_updates(delta_worker(5,statements=third['user_guidance']),third,[])=={}


def test_expired_legacy_frozen_guidance_identifies_only_the_withdrawn_public_statement():
    from scidiscovery.research_loop import user_guidance
    kept=delta_guidance('a',text='Keep this instruction.')
    withdrawn=delta_guidance('b',text='Withdraw this exact instruction. '+'長'*2000)
    first=delta_worker(1,statements=[kept,withdrawn]);third=delta_worker(3,statements=[kept])
    [expired]=native._same_thread_updates(third,first,[])['user_guidance']['expired']
    assert expired['guidance_id']=='b'*32
    assert expired['previous_statement']==dict(node='W001',path='science-task.json',pointer='/user_guidance/statements/1')
    assert expired['text_preview'].startswith('Withdraw this exact instruction.')
    assert expired['text_omitted'] and len(expired['text_preview'].encode())<=512
    assert expired['size_bytes']==len(withdrawn['text'].encode())
    frozen_view=user_guidance.public(first)['user_guidance']
    assert all('guidance_id' not in row and 'revision' not in row for row in frozen_view['statements'])
    public=native._identified_guidance_view(first,frozen_view)['statements']
    assert [(row['guidance_id'],row['revision']) for row in public]==[('a'*32,1),('b'*32,1)]
    historical=dict(kept);historical.pop('guidance_id');historical.pop('revision')
    assert user_guidance.public(dict(user_guidance=[historical]))['user_guidance']['statements'][0]['text']==kept['text']


def test_uncalibrated_prior_runtime_resends_current_facts_and_identifies_prior_expiries():
    kept=delta_guidance('a',text='Current retained instruction.')
    old=delta_guidance('b',scope='next',text='Previous one-task instruction.')
    first=delta_worker(1,statements=[kept,old]);third=delta_worker(3,statements=[kept])
    prompt,_,_=native.render_scientific_request(third,c.response_instructions(third),dict(
        context_mode='same_context',worker_continuation=dict(mode='resume_requested',advice_step=2)),
        backend_name='codex',instruction_transport='developer',requester_job=first,
        requester_facts_delivered=False)
    assert kept['text'] in prompt and third['goal_text'] not in prompt
    assert '"global_materials":[{"path":"inputs/global/objective.md"}]' in prompt
    assert old['text'] in prompt and '"pointer":"/user_guidance/statements/1"' in prompt


def test_exact_live_receipts_reuse_research_and_expire_next_once_across_w1_w3_w5():
    live=[dict(delta_guidance('a',scope='next'),input_id='1'*32),
        dict(delta_guidance('b',scope='research'),input_id='2'*32)]
    first=delta_worker(1);third=delta_worker(3,statements=[live[1]])
    updates=native._same_thread_updates(third,first,live)['user_guidance']
    assert updates['statements']==[] and updates['expired']==[dict(guidance_id='a'*32,revision=1,input_id='1'*32)]
    assert native._same_thread_updates(first,first,live)=={}
    uncalibrated=native._same_thread_updates(third,first,live,reuse_prior=False)
    assert uncalibrated['user_guidance']['statements']==[]
    assert uncalibrated['user_guidance']['expired']==updates['expired']
    assert native._same_thread_updates(delta_worker(5,statements=[live[1]]),third,[])=={}
    unknown=native._same_thread_updates(third,first,[])['user_guidance']
    assert [row['guidance_id'] for row in unknown['statements']]==['b'*32]
    assert unknown['expired']==[]


def test_new_guidance_revisions_goal_changes_and_frozen_material_updates_are_bounded():
    old=delta_guidance('a',revision=1)
    changed=delta_guidance('a',revision=2,kind='goal_change',text='New required target.')
    long=delta_guidance('b',text='界'*2000)
    first=delta_worker(1,statements=[old]);third=delta_worker(3,statements=[changed,long])
    third['global_materials'].append(dict(path='inputs/global/updated.md'))
    third['global_update_texts']=[dict(path='inputs/global/updated.md',text='字'*2000)]
    updates=native._same_thread_updates(third,first,[])
    assert updates['user_guidance']['statements'][0]['kind']=='goal_change'
    assert updates['user_guidance']['statements'][0]['text']=='New required target.'
    omitted=updates['user_guidance']['statements'][1]
    assert omitted['text_omitted'] and omitted['original']==dict(
        path='science-task.json',pointer='/user_guidance/statements/1/text')
    expired=updates['user_guidance']['expired']
    assert expired[0]['guidance_id']=='a'*32 and expired[0]['revision']==1
    assert expired[0]['previous_statement']==dict(node='W001',path='science-task.json',pointer='/user_guidance/statements/0')
    assert updates['global_update_texts']==[dict(path='inputs/global/updated.md',text_omitted=True,size_bytes=6000)]
    assert native._same_thread_updates(third,third,[])=={}


def test_missing_predecessor_proof_and_changed_tool_binding_send_current_constraints():
    first=delta_worker(1);third=delta_worker(3,statements=[delta_guidance('a',
        kind='goal_change',text='Current required target.')])
    third['global_materials'].append(dict(path='inputs/global/updated.md'))
    third['global_update_texts']=[dict(path='inputs/global/updated.md',text='Current frozen requirement.')]
    for prior,binding in [(None,True),(first,False)]:
        prompt,_,_=native.render_scientific_request(third,c.response_instructions(third),dict(
            context_mode='same_context',worker_continuation=dict(mode='resume_requested',advice_step=2)),
            backend_name='codex',instruction_transport='developer',requester_job=prior,
            execution_binding_unchanged=binding)
        assert '"stage_response":' in prompt and '"role_contract":' in prompt and 'Required: ' in prompt
        assert 'Current required target.' in prompt and '"kind":"goal_change"' in prompt
        assert 'Current frozen requirement.' in prompt and 'inputs/global/updated.md' in prompt
        assert third['goal_text'] not in prompt and 'inputs/global/objective.md' in prompt


def test_execution_reuse_requires_actual_delivered_calibration_and_preserves_tool_changes():
    from scidiscovery.research_loop import turn_input
    first=delta_worker(1);third=delta_worker(3)
    interface=dict(capabilities=dict(query=True),result_protocol='original-v1')
    binding=native._execution_request_binding(third,{},interface,['exp'],None,dict(name='blocking-exp'))
    digest=turn_input.digest(binding)
    outcome=dict(native_started=True,native_activity_observed=True,thread_id='exact-thread',
        request_execution_binding_sha256=digest)
    session=dict(thread_id='exact-thread')
    assert native._delivered_execution_binding_unchanged(third,first,outcome,session,digest)
    for change in (dict(request_execution_binding_sha256=None),dict(native_started=False),
            dict(native_activity_observed=False),dict(thread_id='foreign-thread'),
            dict(technical_diagnostic=dict(original_call_state='not_submitted'))):
        assert not native._delivered_execution_binding_unchanged(third,first,dict(outcome,**change),session,digest)
    for changed in (None,native._execution_request_binding(third,dict(output_repair={}),interface,['exp'],None,None),
            native._execution_request_binding(third,{},interface,['exp'],None,None)):
        assert not native._delivered_execution_binding_unchanged(third,first,outcome,session,turn_input.digest(changed))
    third['configuration_revision']=dict(revision=2)
    assert not native._delivered_execution_binding_unchanged(third,first,outcome,session,digest)


def _response_delivery(job, *, requester=None, intent=None, proven=False, execution=False, task=None):
    """Render once, retaining only the private owner's response delivery receipt."""
    intent=dict(context_mode='same_context') if intent is None else intent
    receipt={}
    prompt,instruction,schema=native.render_scientific_request(job,
        c.response_instructions(job) if task is None else task,intent,
        backend_name='codex',instruction_transport='developer',requester_job=requester,
        execution_binding_unchanged=execution,response_rules_delivered=proven,
        response_delivery=receipt,
        execution_interface=dict(capabilities=dict(query=True),result_protocol='changed-v2'),
        managed_command=['exp'],managed_tool=dict(name='changed-exp'))
    return prompt,instruction,schema,receipt


def test_independent_response_receipt_keeps_changed_execution_binding_visible_and_chains_delta():
    first=delta_worker(1);third=delta_worker(3);fifth=delta_worker(5)
    prompt,_,schema,receipt=_response_delivery(first)
    assert '"stage_response":' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert 'request_response_binding_sha256' in receipt
    source=dict(native_started=True,native_activity_observed=True,thread_id='exact',**receipt)
    session=dict(thread_id='exact')
    assert native._delivered_response_rules(first,source,session,intent={})
    prompt,_,schema,next_receipt=_response_delivery(third,requester=first,proven=True)
    assert '"stage_response":' not in prompt
    assert backends.renderer('codex').response_guidance(schema) not in prompt
    assert '"mechanism_identity":' in prompt and 'w003.' in prompt
    assert 'Execution: ' in prompt and 'changed-exp' in prompt and 'changed-v2' in prompt
    assert not native._delivered_execution_binding_unchanged(third,first,source,session,'changed')
    assert next_receipt and next_receipt!=receipt
    source=dict(source,**next_receipt)
    assert native._delivered_response_rules(third,source,session,intent={})
    prompt,_,schema,last_receipt=_response_delivery(fifth,requester=third,proven=True)
    assert '"stage_response":' not in prompt and last_receipt
    assert backends.renderer('codex').response_guidance(schema) not in prompt


def test_response_receipt_requires_observed_exact_thread_and_full_prior_contract():
    job=delta_worker(1)
    _,_,_,receipt=_response_delivery(job)
    outcome=dict(native_started=True,native_activity_observed=True,thread_id='exact',**receipt)
    session=dict(thread_id='exact')
    assert native._delivered_response_rules(job,outcome,session,intent={})
    terminal=dict(outcome,native_activity_observed=False,terminal_observed=True)
    assert native._delivered_response_rules(job,terminal,session,intent={})
    for change in (dict(native_started=False),dict(native_activity_observed=False),
            dict(thread_id='foreign'),dict(request_response_binding_sha256=None),
            dict(request_response_binding_sha256='0'*64),
            dict(technical_diagnostic=dict(original_call_state='not_submitted'))):
        assert not native._delivered_response_rules(job,dict(outcome,**change),session,intent={})
    changed=dict(job,step=9)
    assert not native._delivered_response_rules(changed,outcome,session,intent={})
    for intent in (dict(output_repair={}),dict(work_repair={}),dict(continuation_kind='author_closeout'),
            dict(author_closeout={})):
        assert not native._delivered_response_rules(job,outcome,session,intent=intent)
    assert native._response_request_binding(job,{},author=True) is None
    assert native._response_request_binding(job,{},final_return=True) is None


def test_execution_receipt_alone_cannot_attest_response_rules():
    first=delta_worker(1);third=delta_worker(3)
    prompt,_,schema,receipt=_response_delivery(third,requester=first,execution=True)
    assert '"stage_response":' in prompt and '"role_contract":' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert receipt  # This full fallback now establishes an independent receipt.
    source=dict(native_started=True,native_activity_observed=True,thread_id='exact',
        request_execution_binding_sha256='modern-execution-calibration')
    assert not native._delivered_response_rules(first,source,dict(thread_id='exact'),intent={})


def test_response_receipt_does_not_claim_task_file_rules_were_rendered():
    job=delta_worker(1)
    prompt,_,schema,receipt=_response_delivery(job,intent={})
    assert native._direct_task_brief(job,{}) is None
    assert 'science-task.json' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert receipt=={}
    task=dict(c.response_instructions(job),**{'global':dict(objective=job['global_materials'][0]['path'])})
    prompt,_,schema,receipt=_response_delivery(job,intent={},task=task)
    assert '"stage_response":' in prompt and receipt
    assert backends.renderer('codex').response_guidance(schema) in prompt


@pytest.mark.parametrize('kind',['output_repair','work_repair'])
def test_repair_turn_renders_full_rules_menu_without_attesting_ordinary_delivery(kind):
    first=delta_worker(1);third=delta_worker(3)
    intent=dict(context_mode='same_context',**{kind:dict(code='fixture',diagnostic='Exact gap.')})
    prompt,_,schema,receipt=_response_delivery(third,requester=first,intent=intent,proven=True,execution=True)
    assert '"stage_response":' in prompt and '"role_contract":' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert receipt=={}


def test_response_scope_and_schema_transitions_render_full_menu_despite_prior_receipt(monkeypatch):
    first=delta_worker(1);third=delta_worker(3,correction=True)
    prompt,_,schema,receipt=_response_delivery(third,requester=first,proven=True,execution=True)
    assert '"stage_response":' in prompt and receipt=={}
    assert backends.renderer('codex').response_guidance(schema) in prompt
    original_schema=c.result_schema
    def changed_schema(role,protocol,selection,**options):
        schema=original_schema(role,protocol,selection,**options)
        if selection:
            schema=dict(schema,properties=dict(schema['properties'],new_exact_field=dict(type='string')),
                required=[*schema['required'],'new_exact_field'])
        return schema
    monkeypatch.setattr(c,'result_schema',changed_schema)
    third=delta_worker(3);third['selection']={}
    prompt,_,schema,receipt=_response_delivery(third,requester=first,proven=True,execution=True)
    assert '"stage_response":' in prompt and 'new_exact_field' in prompt
    assert backends.renderer('codex').response_guidance(schema) in prompt
    assert receipt


def test_same_thread_inline_update_content_has_one_total_ceiling():
    rows=[delta_guidance(str(number),text='x'*4000,kind='goal_change' if number==0 else 'advice')
        for number in range(5)]
    job=delta_worker(3,statements=rows)
    job['global_update_texts']=[dict(path='inputs/global/new.md',text='y'*4000)]
    updates=native._same_thread_updates(job,delta_worker(1),[])
    texts=[row.get('text','') for row in updates['user_guidance']['statements']]
    texts.extend(row.get('text','') for row in updates.get('global_update_texts',[]))
    assert sum(len(text.encode()) for text in texts)<=8192
    assert updates['user_guidance']['statements'][0]['kind']=='goal_change'
    assert updates['global_update_texts']==[dict(path='inputs/global/new.md',text_omitted=True,size_bytes=4000)]
    assert 'objective' not in updates and job['goal_text'] not in texts


def test_prompt_distinguishes_requested_resume_and_explicit_fallback(tmp_path):
    # Rendering is pure; no provider invocation or model defaults are needed.
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,scientific_response_fields=[],
        native_role_instruction='Own the current W question.')
    rendered={}
    for mode in ('resume_requested','new_context'):
        intent=dict(worker_continuation=dict(version=1,requester_step=1,advice_step=2,
            mode=mode,fallback_reason=None))
        prompt,instruction,schema=native.render_scientific_request(job,{},intent,
            backend_name='protocol',instruction_transport='prompt')
        assert 'inputs/parents/002/conclusion.json' in prompt
        rendered[mode]=(prompt,instruction,schema)
    assert rendered['resume_requested'][0]!=rendered['new_context'][0]
    assert rendered['resume_requested'][1:]==rendered['new_context'][1:]


@pytest.mark.parametrize('role',['H','A','E'])
@pytest.mark.parametrize('mode',['resume_requested','new_context'])
def test_w_receives_only_bound_public_advice_once_with_originals_and_omissions(role,mode):
    original='inputs/parents/002/conclusion.json'
    ref=dict(path=original)
    other=dict(path='inputs/parents/001/conclusion.json')
    artifact='inputs/parents/002/artifacts/observation.csv'
    evidence=dict(label='Measurement',path=artifact)
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,scientific_response_fields=[],
        direct_refs=[other,ref],direct_entry_points=[evidence],
        worker_continuation=dict(advice_step=2),goal_text='Test the retained observation.',
        global_materials=[dict(path='inputs/global/objective.md')])
    result='Advisor observed a partial trend. '+'測'*550
    source=dict(public=dict(scientific_result=result,limitations=['Long caveat '*100,'Small sample.']),
        facts=dict(job=dict(role=role),payload=dict(scientific_result='Private original bytes')),
        member=dict(navigation=dict(path='nodes/fixture/002/index.json')))
    advice=c._parent_view(job,ref,source=source,limitation_bytes=512)
    unrelated=c._parent_view(job,other,source=source,limitation_bytes=512)
    assert 'scientific_result' not in unrelated and 'relation' not in unrelated
    assert advice['scientific_result_truncated'] and 1533<=len(advice['scientific_result'].encode())<=1536
    assert advice['limitations']==['Small sample.'] and advice['limitations_omitted_count']==1
    task=dict(parents=[advice],**{'global':dict(objective=job['global_materials'][0]['path'])})
    intent=dict(context_mode='same_context' if mode=='resume_requested' else 'new_context',
        worker_continuation=dict(version=1,requester_step=1,advice_step=2,mode=mode))
    prompt,instruction,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='developer')
    assert prompt.count(advice['scientific_result'])==1 and advice['scientific_result'] not in instruction
    assert prompt.count(artifact)==1 and 'Small sample.' in prompt and original in prompt
    assert '"scientific_result_truncated":true' in prompt and '"limitations_omitted_count":1' in prompt
    assert 'Private original bytes' not in prompt


def test_same_thread_historical_consultation_without_inline_advice_keeps_original():
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,scientific_response_fields=[])
    original='inputs/parents/002/conclusion.json'
    task=dict(parents=[dict(conclusion=original,role='A')])
    intent=dict(context_mode='same_context',worker_continuation=dict(mode='resume_requested',advice_step=2))
    prompt,_,_=native.render_scientific_request(job,task,intent,backend_name='protocol',
        instruction_transport='prompt')
    assert original in prompt
    assert 'Consultation advice:' not in prompt


@pytest.mark.parametrize('role',['H','A','E'])
@pytest.mark.parametrize('inline',[True,False],ids=['inline','path-only'])
def test_same_session_extraction_return_reminds_w_to_verify_without_changing_static_prefix(role,inline):
    original='inputs/parents/002/conclusion.json'
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,scientific_response_fields=[],
        worker_continuation=dict(advice_step=2))
    parent=dict(conclusion=original,role=role)
    if inline:
        parent.update(relation='consultation_advice',scientific_result='Extracted table values.')
    intent=dict(context_mode='same_session',worker_continuation=dict(version=1,requester_step=1,
        advice_step=2,mode='resume_requested'))
    def render(advisor_role,current_intent):
        prompt,instruction,schema=native.render_scientific_request(job,
            dict(parents=[dict(parent,role=advisor_role)]),current_intent,
            backend_name='codex',instruction_transport='developer')
        # Remove only the changing structured role value before comparing the
        # additional turn guidance selected for extraction advice.
        prompt=prompt.replace('"role":"'+advisor_role+'"','"role":"advisor"')
        return prompt,instruction,schema
    prompt,instruction,schema=render(role,intent)
    control=render('H',intent)
    assert original in prompt
    assert (prompt!=control[0]) is (role=='E')
    assert (instruction,schema)==control[1:]
    if role=='E':
        fresh_intent=dict(context_mode='new_context',worker_continuation=dict(version=1,
            requester_step=1,advice_step=2,mode='new_context'))
        fresh=render(role,fresh_intent)
        assert fresh==render('H',fresh_intent)
        assert fresh[1]==instruction
        repair_intent=dict(intent,output_repair=dict(code='bad_json',diagnostic='fix'))
        assert render(role,repair_intent)==render('H',repair_intent)


def _unsubmitted_consultation_outcome(session):
    return dict(stop_reason='native_launch_failed',native_started=False,returncode=None,
        terminal_observed=False,native_activity_observed=False,native_thread_event=None,
        native_failure=None,cleanup=None,raw_ref=None,thread_id=session['thread_id'],
        native_identity=dict(path=session['path'],home=session['home'],session=session),
        native_stream=dict(size_bytes=0),shared_inputs=dict(enforcement='not_started'),
        metering=dict(has_observation=False,tokens=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)),
        technical_diagnostic=dict(phase='launch_or_declaration',code='native_execution_stopped',
            original_call_state='not_submitted',thread_bound=True,turn_bound=False))


@pytest.mark.parametrize('owner_shape',['inherited_thread','runner_prelaunch','native_launch_failed'])
def test_pending_first_handoff_recovers_real_requester_session_across_workspaces(tmp_path,owner_shape):
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    initial=dict(step=3,**plan)
    outcome=_unsubmitted_consultation_outcome(session)
    if owner_shape!='inherited_thread':
        # runtime._prelaunch_outcome and failed native launch both describe
        # this empty slot without claiming to have attached the inherited W.
        outcome.update(thread_id=None,native_identity=dict(path=None,session=None))
        outcome['technical_diagnostic']['thread_bound']=False
        if owner_shape=='runner_prelaunch':outcome['stop_reason']='watchdog_launch_failed'
    source_work=c.workspace(root,1);current_work=c.workspace(root,3)
    assert source_work!=current_work and session['workspace']==str(source_work)
    with pytest.raises(ValueError,match='session binding'):
        backend.validate_resume_session(session,current_work,session['home'])
    retained=continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)
    assert retained==session
    successor=dict(step=3,attempt=1,continuation_kind='reentry',context_mode='same_session',session=retained)
    continuation._propagate_narrow_scope(initial,successor,last_record=None,new_record=None,source_outcome=outcome)
    # This is the same pure selection consumed by native's attempt>0 preflight.
    source=continuation.consultation_resume_workspace(root,3,intent=successor)
    assert source==source_work
    assert backend.validate_resume_session(retained,source,session['home'])==session
    assert Path(session['path']).read_bytes()==b'opaque original native transcript\n'


@pytest.mark.parametrize('delivered',[False,True])
def test_requester_workspace_is_not_reused_after_unknown_or_delivered_first_turn(tmp_path,delivered):
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    initial=dict(step=3,**continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    outcome=_unsubmitted_consultation_outcome(session)
    if delivered:
        current=dict(session,workspace=str(c.workspace(root,3)))
        outcome.update(native_started=True,returncode=1,cleanup='observed_group_cleaned',
            stop_reason='native_failure_event',native_activity_observed=True,
            native_identity=dict(path=current['path'],home=current['home'],session=current),
            native_thread_event=dict(type='thread.started',thread_id=current['thread_id']))
        outcome['technical_diagnostic'].update(original_call_state='terminal',turn_bound=True)
    else:
        outcome['technical_diagnostic']['original_call_state']='unknown'
    successor=dict(step=3,attempt=1,context_mode='same_session')
    continuation._propagate_narrow_scope(initial,successor,last_record=None,new_record=None,source_outcome=outcome)
    assert continuation.consultation_resume_workspace(root,3,intent=successor)==c.workspace(root,3)
    if delivered:
        assert continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)==current
    else:
        with pytest.raises(continuation.ResumeUnavailable):
            continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)


@pytest.mark.parametrize('action,kind,submission', [
    ('resume_research', 'reentry', 'not_submitted'),
    ('continue_w', 'automatic_recovery', 'initialization_refused'),
    ('resume_research', 'automatic_recovery', 'unknown'),
    ('continue_w', 'reentry', 'unknown'),
    ('resume_research', 'reentry', 'sent'),
    ('continue_w', 'automatic_recovery', 'sent'),
    ('continue_w', 'automatic_recovery', 'legacy_unattested'),
])
def test_recovery_request_delivers_initial_consultation_only_with_non_submission_proof(
        action,kind,submission):
    from copy import deepcopy
    from scidiscovery.research_loop import guidance
    session=dict(thread_id='original-worker',path='/native/session',home='/native/home')
    handoff=dict(version=1,requester_step=1,advice_step=2,mode='resume_requested',fallback_reason=None)
    original=dict(step=3,context_mode='same_context',session=session,worker_continuation=handoff,
        task_ref=dict(path='/instance/jobs/003.json'),native_profile=PROFILE,
        budget_slice=dict(previous_tokens=71,previous_seconds=8))
    outcome=_unsubmitted_consultation_outcome(session)
    if submission=='initialization_refused':
        from scidiscovery.research_loop import native_recovery
        outcome.update(native_started=True,returncode=1,cleanup='observed_group_cleaned',
            stop_reason='native_failure_event',
            native_failure=native_recovery.classify(dict(type='turn.failed',code='connection_error',request_started=False)))
        assert native_recovery.recoverable_source(outcome)
        decision=native_recovery.decision(outcome,native_recovery.policy({}),
            dict(retries=0,continues=0,wait_seconds=0.),session_available=True)
        assert decision['action']=='retry' and not decision['startup_retry']
    if submission=='unknown':outcome['technical_diagnostic']['original_call_state']='unknown'
    if submission=='sent':
        outcome.update(native_started=True,native_activity_observed=True,stop_reason='native_failure_event')
        outcome['technical_diagnostic'].update(original_call_state='terminal',turn_bound=True)
    if submission=='legacy_unattested':outcome.pop('technical_diagnostic')
    originals=deepcopy((original,outcome))
    intent=dict(step=3,attempt=1,continuation_kind=kind,context_mode='same_session',session=session,
        task_ref=original['task_ref'],native_profile=PROFILE,budget_slice=dict(previous_tokens=71,previous_seconds=8))
    continuation._propagate_narrow_scope(original,intent,last_record=None,new_record=None,
        source_outcome=outcome)
    continuation._validate_consultation_handoff(original,intent,outcome)
    pending=submission in {'not_submitted','initialization_refused'}
    assert intent.get('worker_continuation')==(handoff if pending else None)
    assert (original,outcome)==originals and 'scope_source_ref' not in intent
    for field in ('session','task_ref','native_profile','budget_slice'):
        assert intent[field]==original[field]
    mechanism=dict(ordinal=4,mechanism_ref='w001.retained')
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        worker_continuity_version=2,advisory_scope_version=1,worker_view_version=1,
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'],
        scientific_response_fields=[],search=dict(breadth=dict(mechanisms=[mechanism])))
    if action=='continue_w':job['evidence_return']=dict(kind='delivery_correction',step=2,corrections_used=1)
    job['role_purpose_instruction']=guidance.role_contract(job)
    rules=c.response_instructions(job)
    advice=dict(conclusion='inputs/parents/002/conclusion.json',role='A',relation='consultation_advice',
        scientific_result='Retained original A advice.',
        decision_request=dict(question='Exact delivery question.',change_criterion='Exact evidence criterion.'))
    task=dict(rules,parents=[advice])
    prompt,_,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='developer',remaining={},
        execution_interface=dict(capabilities={},result_protocol='local-result-v1'),managed_command=['exp'],
        requester_job=None if pending else job,execution_binding_unchanged=not pending,
        response_rules_delivered=not pending)
    assert ('Retained original A advice.' in prompt)==pending
    assert ('Exact delivery question.' in prompt)==pending
    assert ('"stage_response":' in prompt)==(pending or action=='continue_w')
    assert ('"role_contract":' in prompt)==(pending or action=='continue_w')
    if action=='continue_w':
        assert ('"frozen_mechanisms":[{"number":4,"mechanism_ref":"w001.retained"}]' in prompt)==pending


def test_pending_consultation_handoff_is_exact_and_legacy_omission_is_readable():
    session=dict(thread_id='original-worker',path='/native/session',home='/native/home')
    original=dict(session=session,worker_continuation=dict(mode='resume_requested',advice_step=2))
    outcome=_unsubmitted_consultation_outcome(session)
    old=dict(attempt=1,context_mode='same_session')
    continuation._validate_consultation_handoff(original,old,outcome,accepted_intent=old)
    accepted=dict(old,worker_continuation=dict(original['worker_continuation']))
    continuation._validate_consultation_handoff(original,accepted,None,accepted_intent=accepted)
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation._validate_consultation_handoff(original,old,outcome)
    changed=dict(old,worker_continuation=dict(mode='resume_requested',advice_step=1))
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation._validate_consultation_handoff(original,changed,outcome)
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation._validate_consultation_handoff(original,changed,None,accepted_intent=changed)
    fresh=dict(old,context_mode='new_context')
    continuation._propagate_narrow_scope(original,fresh,last_record=None,new_record=None,source_outcome=outcome)
    assert 'worker_continuation' not in fresh


@pytest.mark.parametrize('mode',['same_context','new_context'])
@pytest.mark.parametrize('summary',[
    pytest.param('Authored advice. '+'測'*550,id='authored'),
    pytest.param('',id='empty'),pytest.param(' \n ',id='whitespace')])
def test_blank_consultation_result_uses_authored_summary_or_exact_original(mode,summary):
    original='inputs/parents/002/conclusion.json';ref=dict(path=original)
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,scientific_response_fields=[],
        direct_refs=[ref],worker_continuation=dict(advice_step=2),
        goal_text='Assess the retained evidence.',global_materials=[dict(path='inputs/global/objective.md')])
    source=dict(public=dict(scientific_result=' \n ',summary=summary,limitations=['Unverified transfer.']),
        facts=dict(job=dict(role='A')),member=dict(navigation=dict(path='nodes/fixture/002/index.json')))
    advice=c._parent_view(job,ref,source=source)
    task=dict(parents=[advice],**{'global':dict(objective=job['global_materials'][0]['path'])})
    intent=dict(context_mode=mode,worker_continuation=dict(advice_step=2,
        mode='resume_requested' if mode=='same_context' else 'new_context'))

    prompt,_,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='developer')

    assert original in prompt
    if summary.strip():
        assert 'Unverified transfer.' in prompt
        assert 'scientific_result' not in advice and advice['summary_truncated']
        assert len(advice['summary'].encode())<=1536
        assert prompt.count(advice['summary'])==1
    else:
        assert not advice.get('scientific_result','').strip() and not advice.get('summary','').strip()
        assert 'Consultation advice:' not in prompt


def test_runner_consumes_accepted_plan_without_reopening_source_originals(tmp_path,monkeypatch):
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    def forbidden(*args,**kwargs):raise AssertionError('Consumer reopened immutable source originals')
    monkeypatch.setattr(c,'read',forbidden)
    monkeypatch.setattr(c,'regular',forbidden)
    monkeypatch.setattr(c,'record_ref',forbidden)
    consumed=continuation.consultation_intent(job,plan,settings=settings,backend=backend)
    assert consumed['session']==session and consumed['worker_context_state']==state


@pytest.mark.parametrize('final',[False,True])
def test_new_reflection_request_requires_complete_investment_binding(final):
    legacy_reflection=dict(version=1,cutoff=dict(total_rounds=0,source_step=None,round_id=None),
        due_reasons=[],budget_fraction=.3,automatic=not final,final=final,investment_cutoff=4,
        review_kind='final_assessment' if final else 'ordinary_reflection',
        reflection_scope='worker_question_clues_evidence')
    with pytest.raises(ValueError):
        c.supervision_binding(legacy_reflection,step=2,research_strategy_version=3)
    legacy={key:value for key,value in legacy_reflection.items()
        if key not in {'investment_cutoff','review_kind','reflection_scope'}}
    with pytest.raises(ValueError):
        c.supervision_binding(legacy,step=2,research_strategy_version=3)
    request=dict(legacy_reflection,policy_version=4,source_w=1,
        adaptive_cutoff=dict(question_revision=1,receipts=4),
        budget_scope=dict(tokens=300,seconds=18,limits=dict(tokens=1000,seconds=60),
            complete=dict(tokens=True,seconds=True)))
    options=dict(step=2,research_strategy_version=3,supervision_policy_version=4,
        supervision_budget_basis=dict(max_tokens=1000,max_seconds=60))
    assert c.supervision_binding(request,**options)==request
    for field in ('investment_cutoff','adaptive_cutoff','policy_version','source_w','budget_scope'):
        incomplete=dict(request);incomplete.pop(field)
        with pytest.raises(ValueError):
            c.supervision_binding(incomplete,**options)


@pytest.mark.parametrize('backend_name,mode,branch', [
    ('codex', 'resume_requested', 'ordinary'),
    ('protocol', 'new_context', 'ordinary'),
    ('codex', 'resume_requested', 'fragment'),
    ('protocol', 'new_context', 'fragment'),
    ('codex', 'resume_requested', 'repair'),
    ('protocol', 'new_context', 'repair'),
    ('codex', 'new_context', 'repair'),
])
def test_actual_continuation_wire_contract_including_repair_allowance_fits(
        tmp_path,backend_name,mode,branch):
    from scidiscovery.research_loop import guidance
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    from test_result_schema import rendered_contract
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,native_subagents=backend_name=='codex',
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'],formal_review_version=1,search={},
        worker_fragment_policy=dict(context='same_session',context_handoff_version=2),
        scientific_work_unit=max(guidance.WORK_UNITS.values(),key=lambda value:len(value.encode())))
    job['scientific_response_fields']=c.response_fields(job,{})
    job['role_purpose_instruction']=guidance.role_contract(job)
    task=c.response_instructions(job)
    backend=backends.selected(dict(native_backend=backend_name,
        native_launcher_argv=['codex'] if backend_name=='codex' else ['independent'],
        native_options={} if backend_name=='codex' else None),
        schema_transport='prompt' if backend_name=='codex' else None)
    intent=dict(worker_continuation=dict(version=1,requester_step=1,advice_step=2,
        mode=mode,fallback_reason=None if mode=='resume_requested' else 'consultation_resume_unsupported_backend'))
    remaining=None
    if branch=='fragment':intent['continuation_kind']='fragment';remaining={}
    if branch=='repair':
        intent['work_repair']=OutputRepairRequired('candidate_recommendation_missing','D'*512).request()
        remaining={}
    context=dict(remaining=remaining,
        budget_status=dict(shared_seconds_remaining=None,shared_observed_tokens_remaining=None),
        execution_interface=dict(capabilities={},result_protocol='local-result-v1',executor='local_execution:command'),
        managed_command=['experiment'])
    size,_,_,_=rendered_contract(tmp_path,job,task,intent,backend,**context)
    if branch=='repair':
        empty=dict(intent,work_repair=dict(intent['work_repair'],diagnostic=''))
        fixed,_,_,_=rendered_contract(tmp_path,job,task,empty,backend,**context)
        assert fixed+512<=c.MAX_FIXED_RESPONSE_BYTES,(backend_name,mode,branch,fixed)
    assert size<=c.MAX_FIXED_RESPONSE_BYTES,(backend_name,mode,branch,size)


def _rpc_refused_consultation_outcome(session, *, stage=2, inherited=False):
    """The native owner's outcome for an explicit app-server stage 1/2 refusal."""
    thread=session['thread_id'] if inherited else None
    failure=dict(category='unknown',event_type='error',codes=['native_rpc_rejected'],statuses=[],
        retry_after_seconds=None,message_patterns=[],not_accepted=True,rpc_code=-32000,submission_stage=stage)
    return dict(stop_reason='native_failure_event',native_started=True,returncode=1,
        terminal_observed=False,native_activity_observed=False,native_thread_event=None,
        native_failure=failure,cleanup='observed_group_cleaned',raw_ref=None,thread_id=thread,
        native_identity=dict(path=session['path'],home=session['home'],session=None),
        native_stream=dict(size_bytes=7),shared_inputs=dict(enforcement='kernel_readonly_mounts'),
        metering=dict(has_observation=False,thread_id=session['thread_id'],turn_id=None,session_binding=None,
            tokens=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0),calls={}),
        terminal_evidence=dict(version=1,source='native_owner_v1',failures=[failure],completed_before=None,
            terminal=None,thread=thread,activity=False,final=None,ambiguous=False),
        technical_diagnostic=dict(phase='thread_response' if stage==2 else 'initialization_response',
            code='rpc_response_unavailable',original_call_state='not_submitted',
            thread_bound=False,turn_bound=False))


def _automatic_successor(initial, outcome, session):
    from scidiscovery.research_loop import native_recovery
    used=dict(continues=0,retries=0,wait_seconds=0.)
    decision=native_recovery.decision(outcome,native_recovery.policy({}),used,session_available=True,
        activity_observed=False,jitter=(37%101)/50.-1)
    assert decision['action']=='retry' and decision['startup_retry'] is False
    intent=dict(step=3,attempt=1,continuation_kind='automatic_recovery',context_mode='same_session',
        session=session,task_ref=initial.get('task_ref'),automatic_recovery=dict(action=decision['action'],
            reason=decision['reason'],startup_retry=False,source_attempt=0,counters=used,
            wait_seconds=decision['delay_seconds']))
    continuation._propagate_narrow_scope(initial,intent,last_record=None,new_record=None,source_outcome=outcome)
    return intent


def _advice_prompt(intent):
    from scidiscovery.research_loop import guidance
    job=dict(role='W',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        worker_continuity_version=2,advisory_scope_version=1,worker_view_version=1,
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'],scientific_response_fields=[],search={})
    job['role_purpose_instruction']=guidance.role_contract(job)
    advice=dict(conclusion='inputs/parents/002/conclusion.json',role='A',relation='consultation_advice',
        scientific_result='Retained original A advice.',
        decision_request=dict(question='Exact delivery question.',change_criterion='Exact evidence criterion.'))
    prompt,_,_=native.render_scientific_request(job,dict(c.response_instructions(job),parents=[advice]),intent,
        backend_name='codex',instruction_transport='developer',remaining={},
        execution_interface=dict(capabilities={},result_protocol='local-result-v1'),managed_command=['exp'])
    return prompt


@pytest.mark.parametrize('stage',[1,2])
@pytest.mark.parametrize('inherited',[False,True])
def test_stage_rpc_refusal_keeps_requester_session_through_accepted_historical_validation(
        tmp_path,monkeypatch,stage,inherited):
    from scidiscovery.research_loop import native_recovery
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    initial=dict(step=3,**continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    outcome=_rpc_refused_consultation_outcome(session,stage=stage,inherited=inherited)
    assert native_recovery.recoverable_source(outcome)
    assert continuation._pending_consultation_handoff(initial,outcome)==initial['worker_continuation']
    retained=continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)
    assert retained==session
    intent=_automatic_successor(initial,outcome,retained)
    assert intent['worker_continuation']==initial['worker_continuation']
    record=root/'native-evidence/003';record.mkdir(exist_ok=True)
    settings=dict(settings,resume_policy=dict(settings['resume_policy'],automatic_recovery={}))
    monkeypatch.setattr(continuation,'automatic_source',lambda root,step,path:dict(outcome))
    # The exact accepted original is validated from facts, not mutable sessions.
    def forbidden(*args,**kwargs):raise AssertionError('Historical validation reopened a mutable session')
    with monkeypatch.context() as patched:
        patched.setattr(backends.Codex,'validate_resume_session',forbidden)
        patched.setattr(c,'read',forbidden)
        continuation.validate_automatic(root,3,intent,prior_record=record,prior_intents=[initial],
            accepted_intent=intent,settings=settings,job=job,final_boundary=(False,False),
            check_current_session=False)
        for changed in (dict(intent,session=dict(session,thread_id='other')),
                {key:value for key,value in intent.items() if key!='worker_continuation'}):
            with pytest.raises(ValueError):
                continuation.validate_automatic(root,3,changed,prior_record=record,prior_intents=[initial],
                    accepted_intent=changed,settings=settings,job=job,final_boundary=(False,False),
                    check_current_session=False)
    # Launch preflight still checks the live session in the requester workspace.
    source=continuation.consultation_resume_workspace(root,3,intent=intent)
    assert source==c.workspace(root,1)
    assert backend.validate_resume_session(intent['session'],source,session['home'])==session
    prompt=_advice_prompt(intent)
    assert 'Retained original A advice.' in prompt and 'Exact delivery question.' in prompt


@pytest.mark.parametrize('change',['stage3_unknown','thread_reported','activity','metered',
    'accepted','foreign_locator','thread_bound_mismatch'])
def test_rpc_refusal_without_exact_unbound_facts_keeps_reconciliation(tmp_path,change):
    from scidiscovery.research_loop import native_recovery
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    initial=dict(step=3,**continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    outcome=_rpc_refused_consultation_outcome(session)
    if change=='stage3_unknown':
        outcome['native_failure'].update(submission_stage=3,not_accepted=False)
        outcome['technical_diagnostic'].update(phase='turn_response',original_call_state='unknown')
    if change=='thread_reported':
        outcome.update(thread_id='foreign',native_thread_event=dict(type='thread.observed',thread_id='foreign'))
    if change=='activity':outcome['native_activity_observed']=True
    if change=='metered':
        outcome['metering'].update(has_observation=True,tokens=dict(input_tokens=5,cached_input_tokens=0,output_tokens=1))
    if change=='accepted':outcome['native_failure']['not_accepted']=False
    if change=='foreign_locator':outcome['native_identity']['path']='/other/session'
    if change=='thread_bound_mismatch':outcome['technical_diagnostic']['thread_bound']=True
    assert continuation._pending_consultation_handoff(initial,outcome) is None
    if change=='stage3_unknown':assert not native_recovery.recoverable_source(outcome)
    with pytest.raises((continuation.ResumeUnavailable,ValueError)):
        continuation._accepted_automatic_session(outcome,original=initial,backend=backend)
    forged=dict(step=3,attempt=1,context_mode='same_session',session=session,
        worker_continuation=dict(initial['worker_continuation']))
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation._validate_consultation_handoff(initial,forged,outcome)
    omitted=dict(step=3,attempt=1,context_mode='same_session',session=session)
    continuation._validate_consultation_handoff(initial,omitted,outcome)
    pending=_rpc_refused_consultation_outcome(session)
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation._validate_consultation_handoff(initial,omitted,pending)


APP_SERVER_STAGE_EVENTS={
    1:[dict(type='error',rpc_rejection=dict(code=-32000,stage=1,not_accepted=True),message='Native RPC rejected'),
        dict(type='transport.diagnostic',diagnostic=dict(phase='initialization_response',code='rpc_response_unavailable',
            original_call_state='not_submitted',thread_bound=False,turn_bound=False))],
    2:[dict(type='error',rpc_rejection=dict(code=-32603,stage=2,not_accepted=True),message='Native RPC rejected'),
        dict(type='transport.diagnostic',diagnostic=dict(phase='thread_response',code='rpc_response_unavailable',
            original_call_state='not_submitted',thread_bound=False,turn_bound=False))],
    3:[dict(type='error',rpc_rejection=dict(code=-32000,stage=3,not_accepted=False),message='Native RPC rejected'),
        dict(type='transport.diagnostic',diagnostic=dict(phase='turn_response',code='rpc_response_unavailable',
            original_call_state='unknown',thread_bound=True,turn_bound=False))],
    'mismatch':[dict(type='thread.observed',thread_id='foreign',transport='codex_app_server',rpc_request_id=2,
            qualified=False,mismatch_fields=['resume_thread']),
        dict(type='transport.diagnostic',diagnostic=dict(phase='thread_response',code='launch_binding_mismatch',
            original_call_state='not_submitted',thread_bound=True,turn_bound=False))]}


def native_transport_facts(backend, events):
    """Fold adapter events exactly as native.run_native does for these fields."""
    facts=dict(thread_reported=False,native_thread_event=None,native_activity_observed=False,
        native_failures=[],technical_diagnostic=None)
    for value in events:
        event=backend.event(value)
        if event.get('transport_diagnostic') is not None:facts['technical_diagnostic']=event['transport_diagnostic']
        if event.get('thread_event') is not None:facts['native_thread_event']=event['thread_event']
        if event.get('failure') is not None:facts['native_failures'].append(event['failure'])
        facts['native_activity_observed']=facts['native_activity_observed'] or bool(event.get('activity'))
        if 'session' in event:facts['thread_reported']=True
    facts['native_failure']=backend.combine_failures(facts['native_failures'])
    return facts


@pytest.mark.parametrize('stage',[1,2,3,'mismatch'])
def test_native_owner_keeps_only_explicit_stage_one_or_two_refusal(stage):
    backend=backends.selected(dict(native_backend='codex',native_launcher_argv=['codex'],native_options={}))
    facts=native_transport_facts(backend,APP_SERVER_STAGE_EVENTS[stage])
    expected=stage in (1,2)
    assert native._presubmission_rpc_rejection(process_started=True,launch_failed=False,**facts) is expected
    if expected:
        assert facts['native_failures'][0]['submission_stage']==stage
        assert native._presubmission_rpc_rejection(process_started=False,launch_failed=False,**facts) is False
        assert native._presubmission_rpc_rejection(process_started=True,launch_failed=True,**facts) is False
        for change in (dict(thread_reported=True),dict(native_activity_observed=True),
                dict(native_thread_event=dict(type='thread.started',thread_id='original-worker')),
                dict(native_failures=facts['native_failures']+[dict(codes=['other'],not_accepted=False)])):
            assert native._presubmission_rpc_rejection(process_started=True,launch_failed=False,
                **dict(facts,**change)) is False


def _presubmission_interrupt_outcome(root, record, backend, session, state, initial, position):
    from scidiscovery.research_loop.native_usage import stream_binding
    work=c.workspace(root,3)
    meter=backend.meter(Path(session['home']),work,session=session,context_state=state)
    outcome=dict(returncode=None,native_started=False,stop_reason='operator_interrupt',thread_id=None,
        cleanup=None,terminal_observed=False,native_failure=None,native_activity_observed=False,
        native_thread_event=None,native_identity=backend.identity(meter,None),native_backend='codex',
        metering=backend.snapshot_observation(meter),
        terminal_evidence=dict(version=1,source='native_owner_v1',failures=[],completed_before=None,
            terminal=None,thread=None,activity=False,final=None,ambiguous=False),
        shared_inputs=dict(enforcement='not_started'),
        operator_interrupt=dict(version=1,position=position,
            request=native.interrupt_binding(record,3,0,initial)))
    if position=='before_native_launch':
        (record/'native.jsonl').touch()
        outcome['native_stream']=stream_binding(record/'native.jsonl')
    return outcome


@pytest.mark.parametrize('position',['before_native_logs','before_native_launch'])
def test_presubmission_operator_interrupt_carries_handoff_only_with_exact_owner_facts(tmp_path,position):
    root,job,settings,session,state=original(tmp_path)
    backend=backends.selected(settings)
    record=continuation.execution.origin(root,3);record.mkdir(parents=True,exist_ok=True)
    initial=dict(step=3,task_ref=c.record_ref(root/'jobs/001.json'),
        **continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE))
    c.write(record/'native-intent.json',initial)
    outcome=_presubmission_interrupt_outcome(root,record,backend,session,state,initial,position)
    handoff=initial['worker_continuation']
    assert continuation._pending_consultation_handoff(initial,outcome)==handoff
    assert continuation._automatic_session_from_facts(root,3,outcome,original=initial,policy=settings)==session
    other_position='before_native_launch' if position=='before_native_logs' else 'before_native_logs'
    for changed in (
            {key:value for key,value in outcome.items() if key!='operator_interrupt'},
            dict(outcome,operator_interrupt=dict(outcome['operator_interrupt'],position=other_position)),
            dict(outcome,operator_interrupt=dict(outcome['operator_interrupt'],
                request=dict(outcome['operator_interrupt']['request'],attempt=1))),
            dict(outcome,native_started=True),dict(outcome,native_activity_observed=True),
            dict(outcome,metering=dict(outcome['metering'],has_observation=True)),
            dict(outcome,native_stream=dict(size_bytes=3))):
        assert continuation._pending_consultation_handoff(initial,changed) is None


class _Head(dict):
    def __init__(self, current_job, **values):
        super().__init__(**values);self.current_job=current_job;self.base={}


def _operator_resume_scene(tmp_path, monkeypatch, source_kind):
    """Ordinary resume_research W reaches operator resume from an unsent slot."""
    from scidiscovery.research_loop import (accepted_budget, budget, correction, fork_runtime, profiles,
        runtime, worker_execution_bridge)
    root,job,settings,session,state=original(tmp_path)
    c.write(root/'jobs/003.json',dict(step=3,role='W'))
    settings=dict(settings,resume_policy=dict(settings['resume_policy'],max_attempts=1))
    backend=backends.selected(settings)
    task=c.record_ref(root/'jobs/003.json')
    origin=continuation.execution.origin(root,3);origin.mkdir(parents=True,exist_ok=True)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    initial=dict(step=3,task_ref=task,operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,**plan)
    c.write(origin/'native-intent.json',initial)
    paths=[origin]
    if source_kind=='quota':
        refused=_rpc_refused_consultation_outcome(session)
        c.write(origin/'native-outcome.json',refused)
        source=origin/'continuations/001';source.mkdir(parents=True)
        previous={name:c.record_ref(origin/name) for name in ('native-intent.json','native-outcome.json')}
        original_intent=dict(_automatic_successor(initial,refused,session),task_ref=task,previous=previous,
            operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION)
        c.write(source/'native-intent.json',original_intent)
        stream=source/'native.jsonl';stream.touch()
        from scidiscovery.research_loop.native_usage import stream_binding
        outcome=dict(stop_reason='provider_quota_exhausted',native_started=False,returncode=None,
            terminal_observed=False,native_activity_observed=False,cleanup=None,native_failure=None,
            thread_id=session['thread_id'],technical_diagnostic=None,native_stream=stream_binding(stream),
            shared_inputs=dict(enforcement='not_started'),provider_quota_source=dict(
                outcome_ref=previous['native-outcome.json'],native_intent_ref=previous['native-intent.json'],
                native_failure=dict(category='permanent',codes=['insufficient_quota'])))
        paths.append(source)
        binding=c.record_ref(source/'native-intent.json')
        for index,name in enumerate(('runner-process.json','watchdog-process.json')):
            c.write(source/name,dict(pid=4000+index,boot_id='boot',start_ticks=1,pgid=4000+index,
                sid=4000+index,ppid=1,task_ref=binding))
        expected_attempt=1
    else:
        source=origin;original_intent=initial
        outcome=_presubmission_interrupt_outcome(root,origin,backend,session,state,initial,source_kind)
        c.write(origin/'interrupt.request',native.interrupt_binding(origin,3,0,initial))
        expected_attempt=0
    c.write(source/'native-outcome.json',outcome)
    accepted=[]
    monkeypatch.setattr(continuation.execution,'records',lambda root,step:list(paths))
    monkeypatch.setattr(continuation,'validate_task',lambda root,step,**kwargs:job)
    monkeypatch.setattr(accepted_budget,'read',lambda root:_Head(dict(step=3,job_ref=task),
        closeout=None,final_return=None,current_native=None))
    monkeypatch.setattr(c,'settings_for_job',lambda *args,**kwargs:settings)
    monkeypatch.setattr(fork_runtime,'local_steps',lambda *args,**kwargs:[])
    monkeypatch.setattr(correction,'gate',lambda *args:None)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    monkeypatch.setattr(worker_execution_bridge,'stopped',lambda *args:None)
    monkeypatch.setattr(profiles,'validate_intent',lambda *args:None)
    monkeypatch.setattr(profiles,'binding',lambda settings,job:dict(native_profile=PROFILE))
    monkeypatch.setattr(budget,'transition',lambda *args:None)
    monkeypatch.setattr(budget,'accept_continuation',lambda *args,**kwargs:dict(previous_tokens=0,previous_seconds=0))
    monkeypatch.setattr(accepted_budget,'accept_native',lambda root,step,record,intent:accepted.append(intent))
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    monkeypatch.setattr(native,'wait_native',lambda *args,**kwargs:'collected')
    ref=dict(path=str(source/'native-intent.json'))
    return root,settings,backend,session,source,original_intent,outcome,expected_attempt,ref,accepted


@pytest.mark.parametrize('source_kind',['quota','before_native_logs','before_native_launch'])
def test_ordinary_resume_research_operator_resume_keeps_requester_session_and_advice(
        tmp_path,monkeypatch,source_kind):
    from scidiscovery.research_loop import delivery_review
    (root,settings,backend,session,source,original_intent,outcome,
        expected_attempt,ref,accepted)=_operator_resume_scene(tmp_path,monkeypatch,source_kind)
    job=continuation.validate_task(root,3)
    assert not delivery_review.scope(job)
    assert not continuation._special_reentry_scope(job,original_intent)
    retained={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json')}
    assert continuation._start_operator_resume(root,3,expected_attempt=expected_attempt,
        native_intent_ref=ref)=='collected'
    [intent]=accepted
    assert intent['continuation_kind']=='operator_resume' and intent['context_mode']=='same_session'
    assert intent['session']==session
    assert intent['worker_continuation']==original_intent['worker_continuation']
    assert {path:path.read_bytes() for path in retained}==retained
    interrupt=c.read(source/'interrupt.request')
    # The native launch-side validator and preflight consume the same facts.
    continuation.validate_operator_resume(root,3,intent,source,source=original_intent,outcome=outcome,
        interrupt=interrupt,saved_checkpoint=None,policy=settings['resume_policy'])
    work=continuation.consultation_resume_workspace(root,3,intent=intent)
    assert work==c.workspace(root,1)
    assert backend.validate_resume_session(intent['session'],work,session['home'])==session
    prompt=_advice_prompt(intent)
    assert 'Retained original A advice.' in prompt and 'Exact delivery question.' in prompt
    omitted={key:value for key,value in intent.items() if key!='worker_continuation'}
    with pytest.raises(ValueError,match='consultation handoff'):
        continuation.validate_operator_resume(root,3,omitted,source,source=original_intent,outcome=outcome,
            interrupt=interrupt,saved_checkpoint=None,policy=settings['resume_policy'])
    if source_kind!='quota':
        forged=dict(outcome,operator_interrupt=dict(outcome['operator_interrupt'],
            request=dict(interrupt,attempt=1)))
        with pytest.raises(ValueError):
            continuation.validate_operator_resume(root,3,intent,source,source=original_intent,outcome=forged,
                interrupt=interrupt,saved_checkpoint=None,policy=settings['resume_policy'])


def test_operator_resume_without_exact_interrupt_facts_does_not_resume_requester(tmp_path,monkeypatch):
    (root,settings,backend,session,source,original_intent,outcome,
        expected_attempt,ref,accepted)=_operator_resume_scene(tmp_path,monkeypatch,'before_native_launch')
    outcome.pop('operator_interrupt')
    c.write(source/'native-outcome.json',outcome)
    with pytest.raises((continuation.ResumeUnavailable,ValueError)):
        continuation._start_operator_resume(root,3,expected_attempt=0,native_intent_ref=ref)
    assert accepted==[]


@pytest.mark.parametrize('route_kind,used,capacity,windows_started,expect_fresh', [
    ('resume_research', 99999, 475000, 1, False),
    ('resume_research', 100000, 475000, 1, True),
    ('resume_research', 63999, 128000, 1, False),
    ('resume_research', 64000, 128000, 1, True),
    ('resume_research', 40000, 475000, 2, False),
    ('resume_research', 100000, 475000, 2, True),
    ('delivery_correction', 427500, 475000, 2, False),
    ('worker_consultation', 427500, 475000, 2, False),
    ('ordinary_continue_w', 427500, 475000, 2, False),
])
def test_consultation_launch_rotates_only_heavy_resume_research_without_reopening_in_intent(
        tmp_path, monkeypatch, route_kind, used, capacity, windows_started, expect_fresh):
    from scidiscovery.research_loop import delivery_review
    root, job, settings, session, state = original(tmp_path)
    job['worker_continuity_version'] = 2
    job['research_strategy_version'] = 3
    advice_job = dict(step=2, role='A', research_strategy_version=3)
    if route_kind in {'resume_research', 'delivery_correction'}:
        advice_job['evidence_return'] = delivery_review.make('delivery_review', 1, 0)
    elif route_kind == 'worker_consultation':
        advice_job['purpose'] = 'worker_consultation'
        advice_job['evidence_return'] = dict(role='W', step=1)
    c.write(root / 'jobs/002.json', advice_job)
    if route_kind == 'delivery_correction':
        job['evidence_return'] = delivery_review.make('delivery_correction', 2, 1)
    outcome_path = root / 'native-evidence/001/native-outcome.json'
    outcome = c.read(outcome_path)
    outcome['metering']['context_windows']['windows_started'] = windows_started
    outcome['metering']['context'] = dict(status='last_reported', current_window=True,
        total_tokens=used, model_context_window=capacity, ratio=used / capacity, observed_at=100.)
    c.write(outcome_path, outcome)
    backend = backends.selected(settings)
    plan = continuation.consultation_launch(root, job, settings=settings, backend=backend, profile=PROFILE)
    if expect_fresh:
        assert plan['context_mode'] == 'new_context' and 'session' not in plan
        assert plan['worker_continuation'] == dict(version=1, requester_step=1, advice_step=2,
            mode='new_context', fallback_reason='consultation_resume_context_size_exceeded')
    else:
        assert plan['context_mode'] == 'same_context' and plan['session'] == session
        assert plan['worker_continuation']['mode'] == 'resume_requested'
    with monkeypatch.context() as accepted:
        def forbidden(*args, **kwargs):
            raise AssertionError('Accepted intent reopened its source')
        accepted.setattr(c, 'read', forbidden)
        consumed = continuation.consultation_intent(job, plan, settings=settings, backend=backend)
    assert consumed['worker_continuation'] == plan['worker_continuation']
    assert ('session' in consumed) is (not expect_fresh)


@pytest.mark.parametrize('context,windows_started,expect_fresh', [
    (None, 1, False),
    (None, 2, False),
    (dict(status='unavailable', current_window=True, total_tokens=400_000, model_context_window=475_000), 1, False),
    (dict(status='last_reported', current_window=False, total_tokens=400_000, model_context_window=475_000), 1, False),
    (dict(status='last_reported', current_window=True, total_tokens=400_000, model_context_window=0), 1, False),
    # Historical compaction cannot substitute for reliable current-window data.
    (dict(status='unavailable', current_window=True, total_tokens=400_000, model_context_window=475_000), 2, False),
    (dict(status='last_reported', current_window=False, total_tokens=400_000, model_context_window=475_000), 2, False),
])
def test_consultation_launch_does_not_guess_when_context_telemetry_is_absent_or_stale(
        tmp_path, context, windows_started, expect_fresh):
    from scidiscovery.research_loop import delivery_review
    root, job, settings, session, _ = original(tmp_path)
    job['worker_continuity_version'] = 2
    job['research_strategy_version'] = 3
    c.write(root / 'jobs/002.json', dict(step=2, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 1, 0)))
    outcome_path = root / 'native-evidence/001/native-outcome.json'
    outcome = c.read(outcome_path)
    outcome['metering']['context_windows']['windows_started'] = windows_started
    if context is not None:
        outcome['metering']['context'] = context
    c.write(outcome_path, outcome)
    plan = continuation.consultation_launch(root, job, settings=settings,
        backend=backends.selected(settings), profile=PROFILE)
    if expect_fresh:
        assert plan['context_mode'] == 'new_context' and 'session' not in plan
        assert plan['worker_continuation']['fallback_reason'] == 'consultation_resume_context_size_exceeded'
    else:
        assert plan['context_mode'] == 'same_context' and plan['session'] == session
        assert plan['worker_continuation']['mode'] == 'resume_requested'


def _self_contained_delivery_scene(tmp_path):
    """Latest Masked async W1 -> A2 -> W3 shape, without private trial inputs."""
    from scidiscovery.research_loop import delivery_review
    root,job,settings,session,state=original(tmp_path)
    job.update(worker_continuity_version=2,research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_correction',2,1))
    subject=dict(path='inputs/parents/001/artifacts/submission.tar',size_bytes=10240)
    job['direct_materials']=[subject]
    # Compact history deliberately omits candidate facts. Its count is not an
    # identity, and a rejected candidate-memory projection grants no verdict.
    job['history']=dict(view=dict(candidates=dict(count=1,current_candidate=None,
        candidate_facts=[],candidate_facts_omitted_count=1),research_preview=dict(
        candidates=[],diagnostics=[dict(reason='candidate_original_unavailable')])))
    advisor=dict(step=2,role='A',research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review',1,0),
        assessment_handoff=dict(current_w='inputs/parents/001/conclusion.json'),
        direct_refs=[dict(path='inputs/parents/001/conclusion.json')])
    c.write(root/'jobs/002.json',advisor)
    parents={1:dict(job=dict(step=1,role='W',research_strategy_version=3),
        payload=dict(stage_intent='decision',scientific_result='Retained packaged implementation and controls.',
            limitations=['Hidden score unavailable.'],research_memory=dict(candidates=[
                dict(candidate='artifacts/submission.tar',limitations=['Finite controls only.'])])),
        seal=dict(c.read(root/'native-evidence/001/result-identity.json'),materials=[subject])),
        2:dict(job=advisor,payload=dict(next_action='continue_w',
            scientific_result='One geometric restriction needs a bounded check.',limitations=['Case not yet executed.'],
            decision_request=dict(decision='candidate',question='Check a valid wide polynomial pocket.',
                change_criterion='A valid accuracy failure requires repair; agreement resolves this concern.')),
            seal=c.read(root/'native-evidence/002/result-identity.json'))}
    job['worker_continuation']=continuation.consultation_binding(root,job,parents=parents)
    return root,job,parents,settings,session,state,subject


def test_new_self_contained_delivery_correction_uses_fresh_context_and_exact_public_subject(tmp_path,monkeypatch):
    root,job,parents,settings,session,state,subject=_self_contained_delivery_scene(tmp_path)
    with monkeypatch.context() as accepted:
        def forbidden(*args,**kwargs):raise AssertionError('Context classification reopened an original')
        accepted.setattr(c,'read',forbidden)
        job['delivery_context']=continuation.delivery_context_from_facts(job,parents=parents)
    assert job['delivery_context']==dict(version=1,subject=subject)
    backend=backends.selected(settings)
    plan=continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)
    assert plan['context_mode']=='new_context' and 'session' not in plan
    assert plan['worker_continuation']['fallback_reason']=='delivery_correction_self_contained'
    with monkeypatch.context() as accepted:
        accepted.setattr(c,'read',forbidden)
        consumed=continuation.consultation_intent(job,plan,settings=settings,backend=backend)
    assert consumed==dict(worker_continuation=plan['worker_continuation'])
    advisor=parents[2]
    view=c._parent_view(job,job['direct_refs'][1],source=dict(facts=advisor,public=advisor['payload'],
        member=dict(navigation=dict(path='nodes/example/002/index.json'))))
    assert view['correction_subject']==subject
    assert view['decision_request']==advisor['payload']['decision_request']
    assert view['relation']=='consultation_advice'


@pytest.mark.parametrize('change',[
    'research_return','ordinary_consultation','missing_question','missing_criterion','noncandidate',
    'missing_summary','no_declaration','multiple_candidates','prose_candidate','missing_material',
    'unbound_material','changed_size','consumed_correction','extra_request_field',
    'conflicting_nomination','same_name_candidate_reference','malformed_nominations','recommendation_conflict',
])
def test_selective_delivery_context_requires_exact_self_contained_facts(tmp_path,change):
    root,job,parents,settings,session,state,subject=_self_contained_delivery_scene(tmp_path)
    if change=='research_return':
        job.pop('evidence_return');parents[2]['payload']['next_action']='resume_research'
    if change=='ordinary_consultation':
        job.pop('evidence_return');parents[2]['job'].pop('evidence_return')
    if change=='missing_question':parents[2]['payload']['decision_request']['question']=' '
    if change=='missing_criterion':parents[2]['payload']['decision_request'].pop('change_criterion')
    if change=='extra_request_field':parents[2]['payload']['decision_request']['subject']='another object'
    if change=='noncandidate':parents[2]['payload']['decision_request']['decision']='direction'
    if change=='missing_summary':parents[1]['payload']['scientific_result']=''
    if change=='no_declaration':parents[1]['payload'].pop('research_memory')
    if change=='multiple_candidates':parents[1]['payload']['research_memory']['candidates'].append(
        dict(candidate='artifacts/other.tar'))
    if change=='prose_candidate':parents[1]['payload']['research_memory']['candidates'][0]['candidate']='use submission.tar'
    if change=='missing_material':parents[1]['seal']['materials']=[]
    if change=='unbound_material':job['direct_materials']=[]
    if change=='changed_size':job['direct_materials']=[dict(subject,size_bytes=999)]
    if change=='consumed_correction':parents[2]['job']['evidence_return']['corrections_used']=1
    if change in {'conflicting_nomination','same_name_candidate_reference'}:
        candidate='W001-C013/artifacts/other.tar' if change=='conflicting_nomination' else 'W001-C013/artifacts/submission.tar'
        parents[1]['payload']['candidate_nominations']=dict(
            representatives=[dict(candidate=candidate,mechanism_ref='M1')],extras=[])
    if change=='malformed_nominations':parents[1]['payload']['candidate_nominations']=dict(representatives='unknown')
    if change=='recommendation_conflict':parents[1]['payload']['candidate_recommendation']='W001-C013/artifacts/other.tar'
    assert continuation.delivery_context_from_facts(job,parents=parents) is None


def test_empty_nomination_lists_do_not_invent_a_conflicting_subject(tmp_path):
    root,job,parents,settings,session,state,subject=_self_contained_delivery_scene(tmp_path)
    parents[1]['payload']['candidate_nominations']=dict(representatives=[],extras=[])
    assert continuation.delivery_context_from_facts(job,parents=parents)==dict(version=1,subject=subject)


def test_historical_bounded_correction_retains_session_and_fresh_plan_still_checks_source(tmp_path):
    root,job,parents,settings,session,state,subject=_self_contained_delivery_scene(tmp_path)
    backend=backends.selected(settings)
    # Existing frozen W3 has no selective marker, even when equivalent new jobs qualify.
    assert continuation.consultation_launch(root,job,settings=settings,backend=backend,
        profile=PROFILE)['session']==session
    job['delivery_context']=continuation.delivery_context_from_facts(job,parents=parents)
    path=root/'native-evidence/001/native-outcome.json';outcome=c.read(path)
    outcome['stop_reason']='cancelled';c.write(path,outcome)
    with pytest.raises(continuation.ResumeUnavailable):
        continuation.consultation_launch(root,job,settings=settings,backend=backend,profile=PROFILE)


def test_candidate_count_without_an_exact_declaration_never_selects_fresh_context(tmp_path):
    root,job,parents,settings,session,state,subject=_self_contained_delivery_scene(tmp_path)
    parents[1]['payload'].pop('research_memory')
    assert continuation.delivery_context_from_facts(job,parents=parents) is None
