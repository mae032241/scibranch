"""Frozen current readiness authority reaches real task packets and compact notices."""
import json
import subprocess
import sys

import pytest

from scidiscovery.research_loop import accepted_budget, backends, budget_notice, contracts as c
from scidiscovery.research_loop import decision, delivery_review, guidance, native
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_history_handoff import finish
from test_result_schema import rendered_contract
from test_scientific_guidance import prepare


def backend(name):
    return backends.selected(dict(native_backend=name,
        native_launcher_argv=['codex'] if name=='codex' else ['independent'],
        native_options={} if name=='codex' else None),
        schema_transport='prompt' if name=='codex' else None)


@pytest.mark.parametrize('scope',['final_only','delivery_review'])
def test_final_finish_preference_requires_same_output_repair(scope):
    job=dict(role='A',step=2,research_strategy_version=3,
        scientific_response_fields=['decision_request'])
    job.update(dict(final_only=True) if scope=='final_only' else
        dict(evidence_return=delivery_review.make('delivery_review',1,0)))
    value=dict(next_action='finish',candidate_recommendation='retained-candidate',
        scientific_result='None of the candidates satisfies the original requirements.',decision_request=None)
    with pytest.raises(OutputRepairRequired) as error:
        decision.require_request(job,value)
    assert error.value.request()['code']=='a_finish_recommendation_inconsistent'
    assert decision.require_request(job,dict(value,candidate_recommendation=None)) is None


@pytest.mark.parametrize('action',['continue_w','resume_research','deliver'])
def test_final_provisional_preference_is_distinct_from_finish(action):
    job=dict(role='A',step=2,research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review',1,0),
        scientific_response_fields=['decision_request'])
    request=dict(decision='candidate',question='Which observation resolves the remaining gap?',
        change_criterion='A discriminating observation changes the readiness assessment.')
    result=decision.require_request(job,dict(next_action=action,candidate_recommendation='retained-candidate',
        scientific_result='A provisional preference retains its evidence limits.',decision_request=request))
    assert result==(None if action=='deliver' else request)


def test_ordinary_a_finish_semantics_are_not_retroactively_expanded():
    job=dict(role='A',step=2,research_strategy_version=3,scientific_response_fields=[])
    assert decision.require_request(job,dict(next_action='finish',candidate_recommendation='retained-candidate',
        scientific_result='A historical ordinary assessment.')) is None
    # A descriptive purpose string is not the immutable delivery return binding.
    assert decision.require_request(dict(job,purpose='delivery_review'),dict(next_action='finish',
        candidate_recommendation='retained-candidate',scientific_result='A historical ordinary assessment.')) is None


def test_resumed_research_has_chinese_outcome_label():
    from scidiscovery.research_loop.ui_view import A_OUTCOMES
    assert A_OUTCOMES['resume_research']=='恢复研究'


def reviewed(root, step, parent, used):
    return c.build_job(root,step,'A',[parent],
        evidence_return=delivery_review.make('delivery_review',parent,used))


def correction_return(root, job):
    """Seal a declared correction fixture without launching any native work."""
    work=c.workspace(root,job['step']);record=c.host_record(work)
    intent=dict(task_ref=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json'))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,job['step'],record,intent)
    c.write(record/'science-output.json',dict(summary='Bounded correction',
        scientific_result='Retained observation resolves the assigned decision gap.',
        limitations=['Synthetic fixture, no scientific qualification'],
        stage_intent='decision',search_plan=None,implementation_selection=None))
    c.write(record/'usage.json',dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,native_started=False,
        usage=native.usage(root),raw_ref=c.file_ref(record/'science-output.json')))
    c.seal_result(root,job['step'])


@pytest.mark.parametrize('role',['H','W','A','E'])
@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_prepared_current_preserves_worker_led_roles(tmp_path,role,backend_name):
    root=prepare(tmp_path,None,research_strategy_version=3)
    job=c.build_job(root,1,role,[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert job['research_strategy_version']==c.settings(root)['research_strategy_version']==3
    assert job['native_role_instruction']==guidance.ADVISORY_WORKER_FIRST[role]
    assert prompt.count(guidance.ADVISORY_WORKER_FIRST[role])==1
    assert 'If evaluation samples influenced feature selection' not in task.get('role_contract','')
    if role=='A':
        assert 'Return next_action continue_w with decision_request null' in task['role_contract']
        assert 'productive deepening' in task['role_contract']
        assert ('Limit direction diagnosis to cases where W is considering a change of direction or a material '
            'unresolved observation could change it. In that diagnosis, if a negative result supports the change') in task['role_contract']
        assert 'recheck the exact supporting evidence' in task['role_contract']
        assert 'the test and its controls ruled out within their scope' in task['role_contract']
        assert ('Consider a shared mechanism only when multiple relevant observations might share one. '
            'Suggest at most one bounded discriminating observation or test, only if its result could change '
            'the decision') in task['role_contract']
        assert 'If you find none, say so briefly and stop without adding constraints' in task['role_contract']
        assert 'deliver eligible candidate or finish' not in prompt
        assert schema['properties']['next_action']['enum']==['continue_w']
    else:
        assert 'recheck the exact supporting evidence' not in task.get('role_contract','')
    if role=='W':
        assert 'hand over to the final A before delivery' in task['stage_response']
        assert 'consultation_question' in task['stage_response']
        assert 'engineering_check in a result is a sampled engineering check; it is not a training run or an audit.' in prompt
        handoff_guidance=('\nFor stage_intent=decision, briefly state in scientific_result which candidate you would '
            'choose and its intended use, what the most relevant comparisons tested, including conditions and '
            'metric, and any mismatch that could change the choice.')
        direction_guidance=('\nWhen proposing a change of direction, carry forward the strongest unresolved observation '
            'or pattern relevant to that choice in research_memory.clues with exact evidence refs. State what any '
            'negative test driving the change actually tested and ruled out under its conditions. When asking for '
            'advice on direction, put that concrete observation or gap in consultation_question.')
        assert task['stage_response'].endswith(handoff_guidance+direction_guidance)
        assert 'scientific_result' in schema['required']
        assert 'decision_request' not in schema['properties']
        assert 'research_memory' not in schema['required']
        assert 'consultation_question' not in schema['required']
        assert 'research_memory is optional and is a complete snapshot' in task['stage_response']
        assert direction_guidance.strip() not in prompt+instruction
        for suffix in (direction_guidance,handoff_guidance+direction_guidance):
            historical=dict(task,stage_response=task['stage_response'][:-len(suffix)])
            assert task['stage_response'].startswith(historical['stage_response'])
            _,updated_instruction,updated_schema=native.render_scientific_request(job,historical,{},
                backend_name=backend_name,instruction_transport='prompt')
            assert suffix.strip() in updated_instruction
            assert updated_instruction.count(direction_guidance.strip())==1
            assert c.STAGE_INTENT_HEADER not in updated_instruction
            assert updated_schema==schema
    assert guidance.policy(guidance.ADVISORY_WORKER_FIRST)==guidance.ADVISORY_WORKER_FIRST


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('scope',['consultation','check_in'])
def test_mid_research_direction_advice_returns_to_worker(backend_name,scope):
    job=dict(role='A',step=2,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'])
    if scope=='consultation':job['purpose']='worker_consultation'
    else:job['supervision_request']=dict(review_kind='ordinary_reflection')
    task=c.response_instructions(job)
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert guidance.advisory_assessment(job)
    assert ('Limit direction diagnosis to cases where W is considering a change of direction or a material '
        'unresolved observation could change it. In that diagnosis, if a negative result supports the change') in task['role_contract']
    assert 'recheck the exact supporting evidence' in task['role_contract']
    assert 'the test and its controls ruled out within their scope' in task['role_contract']
    assert ('Consider a shared mechanism only when multiple relevant observations might share one. '
        'Suggest at most one bounded discriminating observation or test, only if its result could change '
        'the decision') in task['role_contract']
    assert 'W then chooses whether to fix it' in task['role_contract']
    assert 'If you find none, say so briefly and stop without adding constraints' in task['role_contract']
    assert 'decision_request null' in task['role_contract']
    assert schema['properties']['next_action']['enum']==['continue_w']
    assert 'recheck the exact supporting evidence' not in prompt+instruction
    assert 'delivery_selection' not in task


@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_prepared_readiness_then_one_correction_and_reassessment(tmp_path,backend_name):
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    first=reviewed(root,2,1,0)
    task=c.read(c.workspace(root,2)/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(first,task,{},
        backend_name=backend_name,instruction_transport='prompt')
    assert first.get('purpose') is None and not first.get('final_only')
    assert guidance.purpose(first)=='delivery_review'
    assert set(schema['properties']['next_action']['enum'])=={'deliver','finish','continue_w','resume_research'}
    assert task['role_contract'].count(guidance.DELIVERY_JUDGMENT)==1
    assert 'direction diagnosis' not in task['role_contract']
    assert 'recheck the exact supporting evidence' not in task['role_contract']
    assert guidance.DELIVERY_JUDGMENT not in prompt+instruction
    assert 'By default, prefer delivering the best usable retained candidate' in task['role_contract']
    assert 'even when a scientific target is missed or unverified' in task['role_contract']
    assert ('Distinguish criteria for scientific success or qualification from explicit conditions governing '
        'delivery permission or completeness') in task['role_contract']
    assert 'Follow those conditions as declared' in task['role_contract']
    assert 'Delivery does not certify that a quality target was met' in task['role_contract']
    assert 'identify supported achievements, shortcomings and material uncertainty' in task['role_contract']
    assert 'including incomplete work, transfer uncertainty and unverified targets' in task['role_contract']
    assert 'Choose finish only if no retained candidate can be responsibly delivered' in task['role_contract']
    assert 'substantial factual conflict or material uncertainty makes even the best candidate unsuitable' in task['role_contract']
    assert 'Poor proxy performance alone does not establish a delivery failure' in task['role_contract']
    evaluation_guidance=('If evaluation samples influenced feature selection, model selection or tuning, treat the '
        'score as a conditional diagnostic.')
    correction_guidance=('Assess whether the decisive comparisons cover the candidate\'s intended use and the task '
        'metric. When material counterevidence or a mismatch in that coverage could change the candidate or delivery '
        'choice, and a plausible alternative still lacks a relevant comparison that is feasible within the '
        'original budget, use the available single bounded continue_w comparison. Comparisons on a different '
        'question do not settle this choice. Name the unresolved choice and the observation that would change it. W chooses '
        'how to compare. Distinguishing alternatives can improve candidate selection while the scientific target '
        'remains unverified.')
    assert evaluation_guidance in task['role_contract']
    assert correction_guidance in task['role_contract']
    assert 'unused budget does not require more work' in task['role_contract']
    assert 'Only deliver authorises the exact candidate' in task['role_contract']
    assert task['role_contract']==first['role_purpose_instruction']
    assert 'Read science-task.json and the inputs it names' in prompt
    assert 'one' in task['delivery_selection'] and 'decision_request' in task['delivery_selection']
    request_shape='decision_request {decision: candidate|mechanism|compliance, question, change_criterion}'
    nonblank='a nonblank question and change_criterion'
    assert request_shape in task['delivery_selection']
    assert nonblank in task['delivery_selection']
    # Current rules also repair an older frozen task's incomplete instructions.
    _,updated_instruction,_=native.render_scientific_request(first,
        dict(task,delivery_selection='continue_w=one gap; concrete decision_request required'),{},
        backend_name=backend_name,instruction_transport='prompt')
    assert request_shape in updated_instruction
    assert nonblank in updated_instruction
    assert 'The research goals are unchanged.' not in prompt+instruction
    originals={path:path.read_bytes() for path in (root/'jobs/002.json',c.workspace(root,2)/'science-task.json')}
    assert reviewed(root,2,1,0)==first
    assert all(path.read_bytes()==data for path,data in originals.items())
    finish(root,2,'A',[1],action='continue_w')
    correction=c.build_job(root,3,'W',[2],
        evidence_return=delivery_review.make('delivery_correction',2,1))
    task=c.read(c.workspace(root,3)/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(correction,task,{},
        backend_name=backend_name,instruction_transport='prompt')
    assert guidance.purpose(correction)=='delivery_correction'
    assert set(schema['properties']['stage_intent']['enum'])=={'continue','handoff','decision'}
    assert schema['properties']['search_plan']==dict(type='null')
    assert 'within the remaining original budget' in task['role_contract']
    assert 'widen the research or consult other roles' in task['role_contract']
    assert evaluation_guidance not in task['role_contract']
    assert 'For stage_intent=decision, briefly state in scientific_result' not in task['stage_response']
    assert 'When proposing a change of direction' not in task['stage_response']
    assert 'The research goals are unchanged.' not in prompt+instruction and 'revise_h: ask H' not in task['stage_response']
    correction_return(root,correction)
    final=reviewed(root,4,3,1)
    task=c.read(c.workspace(root,4)/'science-task.json')
    prompt,_,schema=native.render_scientific_request(final,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert evaluation_guidance in task['role_contract']
    assert correction_guidance in task['role_contract']
    assert 'direction diagnosis' not in task['role_contract']
    assert 'recheck the exact supporting evidence' not in task['role_contract']
    assert 'compare new and still-competitive retained candidates against the same task standards' in task['role_contract']
    assert 'weighting proxies by target relevance and independence' in task['role_contract']
    assert 'If evidence remains inconclusive, prefer delivering the best usable candidate with its limitations stated' in task['role_contract']
    assert 'Read science-task.json and the inputs it names' in prompt
    assert set(schema['properties']['next_action']['enum'])=={'deliver','finish','resume_research'}
    assert 'continue_w' not in schema['properties']['next_action']['enum']
    assert 'The one bounded correction has been used; resume_research remains available.' in task['delivery_selection']


@pytest.mark.parametrize('invalid_request,decision_kind',[
    (dict(question='Which retained observation changes readiness?',change_criterion='A supported gap changes acceptance'),'candidate'),
    (dict(decision='unknown',question='Which observation?',change_criterion='A supported gap'),'mechanism'),
    (dict(decision='candidate',question=' ',change_criterion='A supported gap'),'compliance'),
    (dict(decision='candidate',question='Which observation?',change_criterion='\t'),'candidate'),
])
@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_delivery_review_repair_discloses_and_accepts_complete_request(tmp_path,invalid_request,decision_kind,action):
    job=dict(role='A',step=2,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,evidence_return=delivery_review.make('delivery_review',1,0),
        scientific_response_fields=['decision_request'])
    value=dict(summary='One readiness gap',scientific_result='The retained observation leaves a bounded readiness gap.',
        limitations=['No new authorization'],next_action=action,route_reason='Resolve this gap',
        candidate_recommendation=None,decision_request=invalid_request)
    with pytest.raises(OutputRepairRequired) as error:
        decision.require_request(job,value)
    repair=error.value.request()
    assert repair['code']=='a_delivery_review_incomplete'
    shape='decision_request:{decision:candidate|mechanism|compliance,question,change_criterion}'
    assert shape in repair['diagnostic'] and 'question/change_criterion nonblank' in repair['diagnostic']
    prompt,_,_=native.render_scientific_request(job,c.response_instructions(job),dict(output_repair=repair),
        backend_name='codex',instruction_transport='prompt')
    assert shape in prompt
    corrected=dict(decision=decision_kind,question='Which retained observation changes readiness?',
        change_criterion='A supported gap changes acceptance')
    original=tmp_path/'science-output.json'
    c.write(original,dict(value,decision_request=corrected))
    repaired=c.science_payload(original,'A',**c.response_options(job))
    assert decision.require_request(job,repaired)==corrected
    assert {key:item for key,item in repaired.items() if key!='decision_request'}=={
        key:item for key,item in value.items() if key!='decision_request'}


def test_retained_review_packets_stay_frozen_while_current_route_is_disclosed(tmp_path,monkeypatch):
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    schema=c.result_schema;instructions=c.response_instructions
    def old_schema(*args,**kwargs):
        value=schema(*args,**kwargs)
        choices=value['properties'].get('next_action',{}).get('enum',[])
        if 'resume_research' in choices:choices.remove('resume_research')
        return value
    def old_instructions(job):
        value=instructions(job)
        if delivery_review.scope(job)=='delivery_review':
            value['delivery_selection']='deliver, finish, or one bounded continue_w correction.'
        return value
    with monkeypatch.context() as frozen:
        frozen.setattr(c,'result_schema',old_schema)
        frozen.setattr(c,'response_instructions',old_instructions)
        job=reviewed(root,2,1,0)
    work=c.workspace(root,2);record=c.host_record(work)
    paths=(root/'jobs/002.json',work/'science-task.json',record/'science-result.schema.json')
    originals={path:path.read_bytes() for path in paths}
    assert 'resume_research' not in c.read(paths[-1])['properties']['next_action']['enum']
    assert reviewed(root,2,1,0)==job
    task=c.read(work/'science-task.json')
    prompt,_,projected=native.render_scientific_request(job,task,{},backend_name='codex',instruction_transport='prompt')
    assert 'resume_research' in projected['properties']['next_action']['enum']
    assert 'resume_research returns to ordinary W research' in prompt
    assert all(path.read_bytes()==data for path,data in originals.items())


@pytest.mark.parametrize('scope',['ordinary','protected'])
def test_resume_research_is_not_an_ordinary_or_protected_a_action(tmp_path,scope):
    job=dict(role='A',step=3,research_strategy_version=3,advisory_scope_version=1)
    if scope=='protected':job.update(purpose='closeout',final_only=True,delivery_sources=dict(items=[{}]))
    raw=tmp_path/'science-output.json'
    c.write(raw,dict(summary='Unfinished science',scientific_result='A broader question remains.',limitations=[],
        next_action='resume_research',route_reason='Return to research',decision_request=dict(decision='mechanism',
            question='Which explanation survives?',change_criterion='Discriminating evidence changes the conclusion.')))
    with pytest.raises(OutputRepairRequired):c.science_payload(raw,'A',**c.response_options(job))


@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_protected_current_uses_shared_delivery_judgment_without_new_work(tmp_path,backend_name):
    job=dict(role='A',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,advisory_scope_version=1,
        purpose='closeout',final_only=True,delivery_sources=dict(items=[dict(candidate='retained')]),
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'])
    task=c.response_instructions(job)
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt',final_return=True)
    assert set(schema['properties']['next_action']['enum'])=={'deliver','finish'}
    assert task['role_contract'].count(guidance.DELIVERY_JUDGMENT)==1
    assert guidance.DELIVERY_JUDGMENT not in prompt+instruction
    assert 'Judge only the evidence that was retained' in task['role_contract']
    assert 'If delivery is available, choose deliver or finish; otherwise finish' in task['role_contract']
    assert 'Only deliver authorises the exact candidate' in task['role_contract']
    assert 'A candidate being available' not in prompt+instruction
    assert 'you may decline all of them' not in prompt+instruction
    assert 'without starting a new role, audit or experiment' in prompt
    assert 'If evaluation samples influenced feature selection' not in task['role_contract']
    assert 'recompute headline results' not in task['role_contract']
    assert 'Assess whether the decisive comparisons cover' not in task['role_contract']
    assert 'When material counterevidence or a mismatch' not in task['role_contract']
    assert 'On reassessment' not in task['role_contract']
    assert 'direction diagnosis' not in task['role_contract']
    assert 'recheck the exact supporting evidence' not in task['role_contract']
    final_report=guidance.final_report()
    assert 'No new role, experiment, audit, wait or correction is possible' in final_report
    assert 'Use finish to decline every candidate: give no recommendation' in final_report
    assert 'Use deliver only to select one exact existing candidate' in final_report
    assert 'Never report a submission as successful unless it was' in final_report
    assert guidance.DELIVERY_JUDGMENT not in final_report
    assert 'continue_w' not in schema['properties']['next_action']['enum']
    assert 'resume_research' not in schema['properties']['next_action']['enum']
    raw=tmp_path/'science-output.json'
    c.write(raw,dict(summary='No usable delivery',scientific_result=(
        'Every retained candidate lacks the required output fields, so none can be used under the declared '
        'delivery completeness condition.'),limitations=['Synthetic finding; required fields cannot be recovered'],
        next_action='finish',route_reason='No candidate satisfies required delivery completeness',
        candidate_recommendation=None))
    assert c.science_payload(raw,'A',**c.response_options(job))['candidate_recommendation'] is None
    c.write(raw,dict(c.read(raw),next_action='deliver'))
    with pytest.raises(OutputRepairRequired,match='explicit existing candidate'):
        c.science_payload(raw,'A',**c.response_options(job))


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('scope',['ordinary','research','review','reassessment','correction','protected'])
@pytest.mark.parametrize('repair',[False,True])
def test_current_fixed_contract_with_enabled_fields_keeps_existing_bound(tmp_path,backend_name,scope,repair):
    role='W' if scope in {'research','correction'} else 'A'
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,advisory_scope_version=1,
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role],formal_review_version=1)
    if scope in {'review','reassessment','correction'}:
        job['evidence_return']=delivery_review.make('delivery_correction' if role=='W' else 'delivery_review',
            2,0 if scope=='review' else 1)
    if scope=='protected':job.update(purpose='closeout',final_only=True,delivery_sources=dict(items=[{}]))
    if role=='W':job.update(search={},worker_fragment_policy=dict(version=2,context='same_session'),
        scientific_work_unit=max(guidance.WORK_UNITS.values(),key=lambda value:len(value.encode())))
    job['scientific_response_fields']=c.response_fields(job,{})
    if role=='W':job['scientific_response_fields']+=['mechanism_findings','candidate_nominations']
    job['role_purpose_instruction']=guidance.role_contract(job)
    task=c.response_instructions(job)
    intent={};remaining=None
    repair_field='work_repair' if role=='W' else 'output_repair'
    if repair:
        intent[repair_field]=OutputRepairRequired('candidate_recommendation_missing','D'*512).request()
        remaining={}
    context=dict(remaining=remaining,final_return=scope=='protected',
        budget_status=dict(shared_seconds_remaining=None,shared_observed_tokens_remaining=None),
        execution_interface=dict(capabilities={},result_protocol='local-result-v1',executor='local_execution:command') if role=='W' else None,
        managed_command=['experiment'] if role=='W' else None)
    size,_,_,_=rendered_contract(tmp_path,job,task,intent,backend(backend_name),**context)
    if repair:
        empty=dict(intent,**{repair_field:dict(intent[repair_field],diagnostic='')})
        fixed_size,_,_,_=rendered_contract(tmp_path,job,task,empty,backend(backend_name),**context)
        assert fixed_size+512<=c.MAX_FIXED_RESPONSE_BYTES
    assert size<=c.MAX_FIXED_RESPONSE_BYTES


@pytest.mark.parametrize('version',[3])
def test_exhausted_ordinary_a_notice_returns_advice_to_worker(version):
    job=dict(role='A',research_strategy_version=version,advisory_scope_version=1)
    text=budget_notice.closeout_notice(job,{},dimension='token',target_reached=False,
        shared_reached=True,shared_exhausted=True)['text']
    assert 'return advice with continue_w and decision_request=null' in text
    assert 'W judges it; no direct work or finalization' in text
    assert len(text.encode())<=200


@pytest.mark.process_e2e
@pytest.mark.parametrize('scope,used,exhausted',[
    ('delivery_review',0,False),('delivery_review',1,False),
    ('delivery_review',0,True),('delivery_correction',1,False),('delivery_correction',1,True)])
def test_scoped_notice_survives_actual_staged_stdlib_hook(tmp_path,scope,used,exhausted):
    job=dict(role='A' if scope=='delivery_review' else 'W',step=3,research_strategy_version=3,advisory_scope_version=1,
        evidence_return=delivery_review.make(scope,2,used))
    alert=budget_notice.closeout_notice(job,{},dimension='token',target_reached=True,
        shared_reached=exhausted,shared_exhausted=exhausted)
    assert len(alert['text'].encode())<=200
    if scope=='delivery_review':
        assert 'reject all' in alert['text']
        if exhausted:assert 'No correction/new W/E/extra FINAL' in alert['text']
        elif used:assert 'No second correction' in alert['text'] and 'resume_research' in alert['text']
        else:assert 'one concrete correction' in alert['text'] and 'resume_research' in alert['text']
    elif exhausted:assert 'No new work/replay' in alert['text']
    else:assert 'exact correction/gaps' in alert['text']
    c.write(tmp_path/'work/budget-status.json',dict(scope=budget_notice.SCOPE,updated_at_unix=123.,
        inflight_usage_unknown=True,target_state='reached',closeout_notices=dict(token=alert)))
    script=budget_notice.stage_helper(tmp_path)
    result=subprocess.run([sys.executable,'-I',str(script),'--work',str(tmp_path),'--attempt','0'],
        input='{}',text=True,capture_output=True,timeout=5)
    assert result.returncode==0,result.stderr
    value=json.loads(result.stdout)
    assert value['hookSpecificOutput']['additionalContext']==alert['text']
    assert budget_notice.hook_output(tmp_path,1) is None


def test_active_final_notice_never_requests_another_final():
    text=budget_notice.closeout_notice(dict(role='A',research_strategy_version=3),{},
        dimension='time',target_reached=True,shared_reached=True,final_return=True)['text']
    assert 'accepted final return' in text and 'No extra FINAL/new work' in text
    assert 'requests protected Final A' not in text
