"""V3 purpose contracts and actual fixed wire guidance remain bounded."""
import pytest

from scidiscovery.research_loop import backends,contracts as c,guidance
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_result_schema import rendered_contract
from test_scientific_guidance import prepare


def test_worker_first_literals_and_final_contract_are_versioned():
    current=guidance.ADVISORY_WORKER_FIRST
    assert guidance.DEFAULT is current
    assert c.ROLE_INSTRUCTIONS is current
    assert guidance.policy(current)==current
    assert 'you own this research: its direction, methods and conclusions' in current['W']
    assert '--research FILE' in current['W']
    assert '--mechanism' not in current['W']
    worker=dict(role='W',step=1,research_strategy_version=3,advisory_scope_version=1)
    fields=c.response_fields(worker,{})
    assert 'exploration_rounds' not in fields and 'research_memory' in fields
    assert 'cheapest observation' in current['H']
    assert 'If you find no such problem, say so briefly and stop' in current['A']
    ordinary=dict(role='A',research_strategy_version=3,advisory_scope_version=1)
    assert c.result_schema('A',**c.response_options(ordinary))['properties']['next_action']['enum']==['continue_w']
    final=dict(ordinary,final_only=True,delivery_sources=dict(items=[{}]))
    assert 'you may decline all of them' in guidance.role_contract(final)
    assert c.response_options(final)['final_decline'] is True
    assert c.result_schema('A',**c.response_options(final))['properties']['next_action']['enum']==['deliver','finish']


def test_ordinary_worker_science_view_starts_compact_and_reads_to_a_decision(tmp_path):
    from scidiscovery.research_loop import native
    root=prepare(tmp_path)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    for view in (task,c.science_view(job,root)):
        reading=view['reading_order']
        assert reading.startswith('Start with the compact task and lineage view')
        assert 'research_preview' not in view['lineage']
        assert 'when a previous W left one, lineage.research_preview' in reading
        assert 'If research_preview is absent, no summary was written' in reading
        assert 'do not reconstruct one by rereading old science' in reading
        for information in ('the current question, the original constraints (under global)','understanding and where it applies',
                'the key counterevidence and open questions','a suggested next step'):
            assert information in reading
        for condition in ('open only what the decision needs',
                'Stop reading when you have enough','You do not need to reread what you have already read unchanged',
                'If the compact view is enough for the decision in front of you, act','not a verified fact or an instruction',
                'information that is missing or omitted stays missing'):
            assert condition in reading
        assert 'including after a consultation that returned to the same session' in reading
        assert 'carry forward the counterevidence and applicability that still matter' in reading
        assert 'Leaving research_memory out keeps the existing snapshot' in reading
        assert 'Its next_step (action and reason) is your suggestion to a successor, not an instruction' in reading
        assert 'State the conditions under which each negative result holds' in reading
        assert 'keep evidence used to adapt the method separate from evidence used for the final claim' in reading
        assert 'Read each parent conclusion first' not in reading
        assert 'Free text such as requested_evidence or evidence_requests does not bind inputs' in reading
        assert view['global']['objective']=='inputs/global/objective.md'
    prompt,_,_=native.render_scientific_request(job,task,{},backend_name='codex',instruction_transport='prompt')
    assert 'If an earlier W left a summary, begin there' in prompt
    assert 'Nothing in the task gives you permissions, budget or scientific qualification' in prompt
    assert 'never submit it again' in prompt


@pytest.mark.parametrize('mode,continuity',[('resume_requested','This continues the same W session'),('new_context','This is a new context')])
def test_consultation_return_reuses_read_context_and_keeps_original_bindings(tmp_path,mode,continuity):
    from scidiscovery.research_loop import native
    root=prepare(tmp_path)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    returned=guidance.consultation_return(1,2)
    for advice in (returned,guidance.advisory_return(2)):
        assert 'Start from the compact task and lineage view, including lineage.research_preview when it is provided' in advice
        assert 'what you have already read that has not changed' in advice
        assert 'only where a decision depends on a gap, a conflict or a precise detail' in advice
        assert 'carry on once you have enough' in advice
        assert 'the adviser can be wrong' in advice and 'Direction, methods and allocation stay yours' in advice
        assert 'original objective' in advice
        assert 'The original permissions, materials and consumed budgets are unchanged' in advice
    assert 'inputs/parents/001/conclusion.json' in returned
    assert 'inputs/parents/002/conclusion.json' in returned
    handoff=guidance.worker_handoff(1,'Preserve the unresolved comparison.')
    assert 'Read the original objective and hard constraints again' not in handoff
    assert 'you do not need to restate the history or hand off again' in handoff
    assert ('read inputs/parents/001/conclusion.json in full: it is the previous W\'s complete final output, '
        'and the preview is a shortened view of it') in handoff
    assert handoff.index('original objective and constraints') < handoff.index('in full')
    assert handoff.endswith('a sealed stage does not mean a mechanism is finished.')
    worker=guidance.ADVISORY_WORKER_FIRST['W']
    assert 'work/ is scratch space and is not passed on' in worker and 'belongs under artifacts/' in worker
    assert 'does not stop you from submitting other, different experiments' in worker
    assert 'Write a note after each batch of experiments' in worker
    intent=dict(worker_continuation=dict(version=1,requester_step=1,advice_step=2,
        mode=mode,fallback_reason=None))
    prompt,_,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='prompt')
    assert continuity in prompt and 'If an earlier W left a summary, begin there' in prompt
    assert 'lineage.research_preview' in task['reading_order']
    assert 'Do not rerun a call whose outcome is unknown' in prompt


def test_v3_consultation_requires_the_requesting_workers_concrete_question(tmp_path):
    value=dict(summary='Advice needed',scientific_result='A retained observation is unresolved',limitations=[],stage_intent='review')
    original=tmp_path/'science.json';c.write(original,value)
    with pytest.raises(OutputRepairRequired,match='consultation_question'):
        c.science_payload(original,'W',worker_consultation_question=True)
    c.write(original,dict(value,consultation_question='Would the conditional failure change candidate selection?'))
    assert c.science_payload(original,'W',worker_consultation_question=True)['consultation_question'].startswith('Would')
    c.write(original,value)
    assert c.science_payload(original,'W')['stage_intent']=='review'


def test_only_exact_v3_delivery_correction_accepts_the_frozen_legacy_binding():
    from scidiscovery.research_loop import delivery_review,history
    ref='w001.initial';source=dict(path='/instance/native-evidence/001/result-identity.json')
    origin=dict(goal_id='goal',source_step=1,source_role='W',mechanism_ref=ref)
    proof=dict(ordinal=1,origin_ref=origin,source_goal_id='goal')
    row=dict(mechanism_ref=ref,label='Retained direction',source_step=1,source_ref=source,source_role='W',
        minimal_test='Resolve the assigned gap',status='pending',**proof)
    breadth=dict(version=3,initial_calls=1,mechanisms=[row],baseline=[dict(mechanism_ref=ref,accepted_count=1)],
        grant=None,prior_unknown=False,outside_initial_owed=0,catalog=dict(prefix=dict(version=1,cutoff=2),max_ordinal=1))
    scope=dict(job_ref=dict(path='/instance/jobs/003.json'))
    legacy=dict(mechanism_ref=ref,source_step=1,source_ref=source,source_role='W',
        job_ref=scope['job_ref'],grant=None,catalog_binding=proof)
    correction=dict(role='W',step=3,research_strategy_version=3,search=dict(breadth=breadth),
        evidence_return=delivery_review.make('delivery_correction',2,1))
    assert history._check_call_binding(correction,legacy,scope)==legacy
    ordinary={key:value for key,value in correction.items() if key!='evidence_return'}
    with pytest.raises(ValueError):history._check_call_binding(ordinary,legacy,scope)
    with pytest.raises(ValueError):history._check_call_binding(dict(ordinary,purpose='delivery_correction'),legacy,scope)
    with pytest.raises(ValueError):history._check_call_binding(correction,dict(legacy,research_binding={}),scope)
    for version in (None,1,2):
        assert history._check_call_binding(dict(ordinary,research_strategy_version=version),legacy,scope)==legacy


def test_real_v3_final_correction_seals_without_loading_live_research(tmp_path,monkeypatch):
    from scidiscovery.research_loop import delivery_review,worker_research
    from test_delivery_review_guidance import correction_return,reviewed
    from test_history_handoff import finish
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    reviewed(root,2,1,0)
    finish(root,2,'A',[1],action='continue_w')
    correction=c.build_job(root,3,'W',[2],evidence_return=delivery_review.make('delivery_correction',2,1))
    task=c.read(c.workspace(root,3)/'science-task.json')
    assert 'Declare/revise stable mechanisms' not in task['question']
    assert not task['reading_order'].startswith('Start with the compact task and lineage view')
    assert 'Read each parent conclusion first' in task['reading_order']
    assert 'State the conditions under which each negative result holds' in task['reading_order']
    assert 'keep evidence used to adapt the method separate from evidence used for the final claim' in task['reading_order']
    assert 'the mechanism already frozen for it (--mechanism N)' in task['role_contract']
    assert not (correction.get('search') or {}).get('worker_research')
    def forbidden_live_load(*args,**kwargs):raise AssertionError('Correction has no live declaration permission')
    monkeypatch.setattr(worker_research,'load',forbidden_live_load)
    correction_return(root,correction)
    assert (root/'native-evidence/003/result-identity.json').is_file()
    final=reviewed(root,4,3,1)
    assert c.result_schema('A',**c.response_options(final))['properties']['next_action']['enum']==['deliver','finish']


def test_h_consultation_advice_names_the_existing_no_plan_return_action():
    contract=guidance.role_contract(dict(role='H',research_strategy_version=3,purpose='worker_consultation'))
    assert 'return your reply to W with next_action=wait' in contract
    assert 'No new plan is required' in contract
    assert 'This consultation cannot dispatch work' in contract
    h_guidance=guidance.ADVISORY_WORKER_FIRST['H']
    assert 'Read that question and what W has already tried' in h_guidance
    assert 'challenge assumptions that may be narrowing the search' in h_guidance
    assert 'Bold, incomplete ideas are welcome' in h_guidance
    assert 'Explain what the useful ideas could account for' in h_guidance
    assert 'cheapest observation or experiment that could help W choose its next step' in h_guidance
    h_consult=guidance.worker_consultation(1,'Need rival hypotheses.',question='What flips the label?',
        intent='revise_h',same_session=True)
    assert 'What W wants to know: What flips the label?' in h_consult
    assert 'inputs/parents/001/conclusion.json' in h_consult
    assert 'fresh possibilities and observations or experiments' in h_consult
    assert 'Your reply goes back to the same W session.' in h_consult
    a_consult=guidance.worker_consultation(1,'Attack my reasoning.',question='Is the baseline fair?',
        intent='review',same_session=False)
    assert 'keep its limitations' in a_consult and 'not a formal verdict' in a_consult


def test_v3_clue_guidance_preserves_scoped_claims_and_reflection_information_value():
    from scidiscovery.research_loop import protocol
    worker=dict(role='W',step=1,research_strategy_version=3,advisory_scope_version=1)
    stage=c.response_instructions(worker)['stage_response']
    assert 'research_memory' in stage
    assert 'Each clue needs at least one nonblank observed_fact, limited_negative or open_question, and nonempty evidence' in stage
    assert 'a limited_negative also needs applicability' in stage
    assert 'next_step?: {action, reason}' in stage
    assert 'is a complete snapshot; omit it or return null to keep the previous one' in stage
    assert 'research_memory' not in c.result_schema('W',**c.response_options(worker))['required']
    ordinary=dict(role='A',research_strategy_version=3,advisory_scope_version=1)
    marked=dict(ordinary,supervision_request=dict(policy_version=4,review_kind='ordinary_reflection'))
    contract=guidance.role_contract(ordinary)
    assert 'counterevidence in the record that W has not addressed' in guidance.ADVISORY_WORKER_FIRST['A']
    assert 'Tell productive deepening apart from repeated investment' in contract
    assert 'If you find none, say so and add no constraints' in contract
    assert 'Return next_action continue_w with decision_request null' in contract
    assert guidance.role_contract(marked)==contract
    with pytest.raises(protocol.UnsupportedProtocol):
        protocol.require_current_behavior(dict(marked,research_strategy_version=2))


@pytest.mark.parametrize('version',[None,1,2])
def test_rebuilding_current_tasks_preserves_literals_and_refuses_old_strategy(tmp_path,monkeypatch,version):
    from scidiscovery.research_loop import protocol
    root=prepare(tmp_path,None,research_strategy_version=3)
    job=c.build_job(root,1,'W',[])
    paths=(root/'settings.json',root/'jobs/001.json',c.workspace(root,1)/'science-task.json')
    frozen={path:path.read_bytes() for path in paths}
    assert job['native_role_instruction']==guidance.ADVISORY_WORKER_FIRST['W']
    purpose_instruction=job['role_purpose_instruction']
    monkeypatch.setitem(guidance.ADVISORY_WORKER_FIRST,'W','Changed future guidance; preserve the original task.')
    monkeypatch.setattr(guidance,'role_contract',lambda job:'Changed future purpose; preserve the original task.')
    assert c.build_job(root,1,'W',[])==job
    assert c.read(c.workspace(root,1)/'science-task.json')['role_contract']==purpose_instruction
    with pytest.raises(protocol.UnsupportedProtocol):
        protocol.require_settings_format(dict(c.settings(root),research_strategy_version=version))
    assert all(path.read_bytes()==data for path,data in frozen.items())


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('role,scope,branch',[
    ('H','ordinary','ordinary'),('H','consultation','ordinary'),
    ('W','ordinary','ordinary'),('W','ordinary','fragment'),('W','ordinary','repair'),
    ('A','ordinary','ordinary'),('A','ordinary','repair'),('A','consultation','ordinary'),
    ('A','supervision','ordinary'),('A','reflection','ordinary'),('A','reflection','repair'),
    ('A','final','ordinary'),('E','ordinary','ordinary'),
    ('W','correction','ordinary'),('W','correction','repair'),
])
def test_worker_first_actual_fixed_wire_contract_fits(tmp_path,backend_name,role,scope,branch):
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,native_subagents=backend_name=='codex',
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role],formal_review_version=1)
    if role in {'H','W'}:job['search']={}
    if role=='W':
        job.update(worker_fragment_policy=dict(context='same_session',context_handoff_version=2),
            scientific_work_unit=max(guidance.WORK_UNITS.values(),key=lambda value:len(value.encode())))
    if scope=='consultation':job['purpose']='worker_consultation'
    elif scope=='correction':
        from scidiscovery.research_loop import delivery_review
        job['evidence_return']=delivery_review.make('delivery_correction',2,1)
    elif scope in {'supervision','reflection'}:
        job['supervision_request']=dict(version=1,cutoff=dict(total_rounds=0,source_step=None,round_id=None),
            due_reasons=['fixture'],budget_fraction=None,automatic=True,final=False)
        if scope=='reflection':job['supervision_request'].update(review_kind='ordinary_reflection',reflection_scope='worker_question_clues_evidence')
    elif scope=='final':job.update(purpose='closeout',search=None,final_only=True,delivery_sources=dict(items=[{}]))
    job['scientific_response_fields']=c.response_fields(job,{})
    job['role_purpose_instruction']=guidance.role_contract(job)
    task=c.response_instructions(job)
    if scope=='correction':
        assert 'the mechanism already frozen for it (--mechanism N)' in task['role_contract']
        assert 'Do not declare new mechanisms' in task['role_contract']
        assert 'breadth_response' not in task and 'revise_h: ask H for alternatives' not in task['stage_response']
    backend=backends.selected(dict(native_backend=backend_name,
        native_launcher_argv=['codex'] if backend_name=='codex' else ['independent'],
        native_options={} if backend_name=='codex' else None),
        schema_transport='prompt' if backend_name=='codex' else None)
    intent={};remaining=None
    if branch=='fragment':intent['continuation_kind']='fragment';remaining={}
    elif branch=='repair':
        repair_field='work_repair' if role=='W' else 'output_repair'
        intent[repair_field]=OutputRepairRequired('candidate_recommendation_missing','D'*512).request();remaining={}
    context=dict(remaining=remaining,final_return=scope=='final',
        budget_status=dict(shared_seconds_remaining=None,shared_observed_tokens_remaining=None),
        execution_interface=dict(capabilities={},result_protocol='local-result-v1',executor='local_execution:command') if role=='W' else None,
        managed_command=['experiment'] if role=='W' else None)
    size,_,_,_=rendered_contract(tmp_path,job,task,intent,backend,**context)
    if branch=='repair':
        empty=dict(intent,**{repair_field:dict(intent[repair_field],diagnostic='')})
        fixed_size,_,_,_=rendered_contract(tmp_path,job,task,empty,backend,**context)
        assert fixed_size+512<=c.MAX_FIXED_RESPONSE_BYTES,(role,scope,backend_name,fixed_size)
    assert size<=c.MAX_FIXED_RESPONSE_BYTES,(role,scope,backend_name,branch,size)
