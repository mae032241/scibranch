"""Frozen current readiness authority reaches real task packets and compact notices."""
import json
import re
import subprocess
import sys

import pytest

from scidiscovery.research_loop import accepted_budget, backends, budget_notice, contracts as c
from scidiscovery.research_loop import decision, delivery_review, guidance, native
from scidiscovery.research_loop import execution_facts, protocol, shared_input_views
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_history_handoff import finish
from test_result_schema import rendered_contract
from test_scientific_guidance import prepare


def backend(name):
    return backends.selected(dict(native_backend=name,
        native_launcher_argv=['codex'] if name=='codex' else ['independent'],
        native_options={} if name=='codex' else None),
        schema_transport='prompt' if name=='codex' else None)


@pytest.mark.parametrize('role',['H','W','A','E'])
def test_current_task_view_binds_inputs_without_host_paths_and_diagnoses_old_versions(tmp_path,role):
    private=tmp_path/'private-host-marker-5d1c';private.mkdir()
    root=prepare(private,None,research_strategy_version=3)
    job=c.build_job(root,1,role,[])
    work=c.workspace(root,1);task=c.read(work/'science-task.json')
    assert job['task_view_version']==c.TASK_VIEW_VERSION==3
    assert 'worker_view_version' not in job
    assert job['public_root']==c.settings(root)['public_root']
    assert c._validate_task_view(root,work,job,view=task)==task
    brief=native._direct_task_brief(job,task)
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name='codex',
        instruction_transport='developer')
    for text in ((work/'science-task.json').read_text(),json.dumps(brief),prompt,instruction):
        assert 'private-host-marker-5d1c' not in text and str(private) not in text
    assert task['global']==dict(objective='inputs/global/objective.md',updates=[])
    with pytest.raises(ValueError,match='input binding'):
        shared_input_views.validate_task_from_facts(job,dict(task,public_root=job['public_root']))
    frozen=(work/'science-task.json').read_bytes()
    for version in (None,2,True):
        old=dict(job)
        if version is None:old.pop('task_view_version')
        else:old['task_view_version']=version
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
            c.require_task_view_version(old)
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view shape'):
            shared_input_views.validate_task_from_facts(old,task)
    assert (work/'science-task.json').read_bytes()==frozen
    if role=='A':
        assert 'experiment_execution' not in task
        assert 'managed_execution_wait' not in task
    else:
        assert 'formal_review_capability' not in task


@pytest.mark.parametrize('correction',['engineering_repair','author_correction','correction_request'])
def test_assessor_correction_uses_its_bound_control_instruction(correction):
    job = dict(role='A', **{correction: dict(reason='implementation_unresolved')})
    assert not guidance.advisory_assessment(job)
    contract = guidance.role_contract(job)
    assert 'correction request in the task instruction' in contract
    assert 'supervision_result' not in contract and 'Returning deliver or finish' not in contract


def test_task_projection_retains_unresolved_and_diagnosed_calls_and_note_uncertainty():
    rows=[dict(call_id=call,status=status,observation_basis='accepted_terminal',
        scientific_result=science,selected_code=None) for call,status,science in (
            ('routine','known_success','available'),('readable','known_success','available'),
            ('invalid','known_success','invalid'),('failed','known_failed','available'),
            ('uncertain','unknown','available'))]
    rows[-1]['public_error']=dict(code='terminal_evidence_missing',diagnostic='Reconcile this same call')
    facts=execution_facts.render(facts=rows,scope=dict(kind='accepted_sources',node='current'),
        public_refs={'readable':dict(result=['inputs/parents/001/experiments/readable/outputs/result.txt']),
            'uncertain':dict(reconcile=['inputs/history/001/calls/uncertain.json'])},
        coverage='accepted_scope')
    facts['navigation']=['inputs/history/001/index.json']
    notes=dict(version=1,scope=dict(kind='accepted_sources',node='current'),note_count=0,
        omitted_rows=0,notes=[],unavailable_notes=[],unavailable_note_count=0,
        coverage='accepted_scope',revision_coverage='complete',navigation=[])
    task=dict(execution_facts=facts,research_notes=notes,
        formal_review_capability=dict(enabled=True,choices=None),
        audit_capability=dict(available=False,unavailable_reason='candidate_audit_disabled'),
        delivery_comparison=dict(rows=[],rule='No comparison rows'),
        lineage=dict(candidates=dict(nominations=dict(distinct_candidate_count=0,
            representatives=[],extras=[],gaps=[],pending_mechanisms=[],diagnostics=[]))))
    original=json.loads(json.dumps(task))
    for role,final in (('W',False),('A',True)):
        job=dict(role=role,step=2)
        if final:job.update(final_only=True)
        projected=c._whitelist_task_view(job,task)
        shown=projected['execution_facts']
        # Completed history stays at its exact index; diagnosed and unknown
        # calls keep their exact IDs, causes and same-call reconciliation.
        expected=['invalid','uncertain'] if final else ['invalid','failed','uncertain']
        assert [row['call_id'] for row in shown['calls']]==expected
        uncertain=shown['calls'][-1]
        assert uncertain==c._compact_model_view(facts['calls'][-1])
        assert uncertain['navigation']['reconcile']==['inputs/history/001/calls/uncertain.json']
        assert shown['observed_calls']==5 and shown['omitted_rows']==5-len(expected)
        assert shown['status_counts']['known_success']==3 and shown['unresolved_calls']==1
        assert shown['navigation']==facts['navigation'] and shown['coverage']=='accepted_scope'
        assert not set(projected)&{'research_notes','formal_review_capability','audit_capability','delivery_comparison'}
        assert 'nominations' not in projected.get('lineage',{}).get('candidates',{})
    assert task==original
    unknown=dict(notes,coverage='partial',revision_coverage='partial',unavailable_note_count=1,
        unavailable_notes=[dict(note_id='N1',diagnostic='research_note_original_unavailable')])
    retained=c._whitelist_task_view(dict(role='W'),dict(research_notes=unknown))['research_notes']
    assert retained['coverage']=='partial' and retained['unavailable_note_count']==1
    assert retained['unavailable_notes']==unknown['unavailable_notes']


@pytest.mark.parametrize('feedback',[dict(status='unavailable',reason='identity_unavailable'),
    dict(status='completed',verdict='revise',independence='verified')])
def test_final_a_sees_acquired_feedback_with_review_action_closed(feedback):
    job=dict(role='A',step=3,final_only=True)
    projected=c._whitelist_task_view(job,dict(formal_review_feedback=feedback,
        formal_review_capability=dict(choices=None)))
    assert projected==dict(formal_review_feedback=feedback)


def test_final_a_omits_only_indexed_accepted_terminal_failures_without_diagnostics():
    def fact(identity,**changes):
        values=dict(call_id=identity,status='known_failed',accepted=dict(call_id=identity),
            observed=None,outputs=['result'],observation_basis='accepted_terminal',native_state='failed')
        return execution_facts.accepted_fact(**dict(values,**changes))
    rows=[fact('routine'),fact('no-output',outputs=[]),fact('no-proof',observation_basis='accepted_call'),
        fact('diagnosed',public_error=dict(code='example',diagnostic='review this failure'))]
    view=execution_facts.render(facts=rows,scope=dict(kind='accepted_sources',node='W001'),
        public_refs={},coverage='accepted_scope')
    assert len(c._task_execution_facts(view,final=True)['calls'])==4
    indexed=dict(view,navigation=['inputs/history/nodes/W001/execution-facts.json'])
    assert [row['call_id'] for row in c._task_execution_facts(indexed,final=True)['calls']]==[
        'no-output','no-proof','diagnosed']
    assert len(c._task_execution_facts(indexed,final=False)['calls'])==4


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
    assert job['handoff_protocol']==c.settings(root)['handoff_protocol']==protocol.CURRENT
    assert 'research_strategy_version' not in job and 'research_strategy_version' not in c.settings(root)
    expected=guidance.WORKER_DELIVERY_OWNER['W'] if role=='W' else guidance.ADVISORY_WORKER_FIRST[role]
    assert job['native_role_instruction']==expected
    assert prompt.count(expected)==1
    assert job['goal_text'] in prompt
    assert guidance.DELIVERY_RETURN_REPAIR not in prompt+instruction
    if 'question' in task:
        assert json.dumps(task['question'],ensure_ascii=False) in prompt
    assert 'Read science-task.json' not in prompt
    if role=='A':
        assert schema['properties']['next_action']['enum']==['continue_w']
    if role=='W':
        assert 'consultation_question' in task['stage_response']
        assert 'scientific_result' in schema['required']
        assert 'decision_request' not in schema['properties']
        assert 'research_memory' not in schema['required']
        assert 'consultation_question' not in schema['required']
        _,_,updated_schema=native.render_scientific_request(job,dict(task,stage_response=''),{},
            backend_name=backend_name,instruction_transport='prompt')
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
    _,_,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert guidance.advisory_assessment(job)
    assert schema['properties']['next_action']['enum']==['continue_w']
    assert 'delivery_selection' not in task


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('question',[
    'For the nominated complete candidate, audit the whole package and answer whether its reported metric is supported.',
    'Answer whether the reported metric is supported.',
])
def test_advisory_candidate_audit_is_conditional_advice_with_ordinary_consultation_route(tmp_path,backend_name,question):
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='review',consultation_question=question)
    job=c.build_job(root,2,'A',[1],evidence_return=dict(role='W',step=1))
    work=c.workspace(root,2)
    paths=(root/'jobs/002.json',work/'science-task.json',c.host_record(work)/'science-result.schema.json')
    originals={path:path.read_bytes() for path in paths}
    task=c.read(work/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='developer' if backend_name=='codex' else 'prompt')
    rendered=prompt+'\n'+instruction if backend_name=='codex' else prompt
    assert job['task_view_version']==c.TASK_VIEW_VERSION
    assert task['role_contract']==job['role_purpose_instruction']
    assert rendered.count(guidance.ADVISORY_CANDIDATE_AUDIT)==1
    assert 'When W nominates a complete candidate and asks for a whole-package audit' in task['role_contract']
    assert 'Otherwise keep the consultation to its requested scope' in task['role_contract']
    for item in ('answer the named question','highest-risk independent original requirements',
            'Do not stop at the first concern',
            'prioritized actionable concerns, checks and uncovered scopes together in scientific_result'):
        assert item in task['role_contract']
    for principle in ('original requirements and exact evidence',
            'proposed witnesses meet the stated input preconditions',
            'cite the requirement, evidence and an actionable check'):
        assert principle in rendered
    assert 'For direction diagnosis, suggest at most one' in task['role_contract']
    assert 'identify the disputed assumptions and observations with different expected outcomes' in task['role_contract']
    assert "do not choose W's explanation from wording alone" in task['role_contract']
    assert task['consultation']['question']==question
    assert question in prompt
    assert schema['properties']['next_action']['enum']==['continue_w']
    assert 'decision_request null' in task['role_contract']
    assert 'delivery_selection' not in task
    assert all(path.read_bytes()==data for path,data in originals.items())


@pytest.mark.parametrize('corrections_used',[0,1])
def test_final_review_routes_work_under_role_contract_material_return_criterion(corrections_used):
    job=dict(role='A',step=2,research_strategy_version=3,advisory_scope_version=1,
        evidence_return=delivery_review.make('delivery_review',1,corrections_used))
    route=c.response_instructions(job)['delivery_selection']
    assert ("Use resume_research when the role contract's material return criterion is met. "
        'This returns to ordinary W research.') in route
    if corrections_used==0:
        assert 'Reserve continue_w for one bounded evidence check whose result A must assess before choosing further work' in route
        assert 'only already-frozen active mechanisms; no declarations or H/A/E' in route
    else:
        assert 'The one bounded correction has been used. Further work meeting the return criterion requires resume_research' in route


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_prepared_readiness_then_return_and_reassessment(tmp_path,backend_name,action):
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    first=reviewed(root,2,1,0)
    task=c.read(c.workspace(root,2)/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(first,task,{},
        backend_name=backend_name,instruction_transport='prompt')
    assert first.get('purpose') is None and not first.get('final_only')
    assert task['parents'][0]['role']=='W'
    assert json.dumps(task['parents'][0]['summary'],ensure_ascii=False) in prompt
    assert task['parents'][0]['scientific_result']
    assert task['parents'][0]['conclusion'] in prompt
    assert task['lineage']['indexes']['nodes'] in prompt
    assert guidance.purpose(first)=='delivery_review'
    assert 'evidence_return' not in task
    assert {'scientific_result','limitations'}<=set(schema['required'])
    assert set(schema['properties']['next_action']['enum'])=={'deliver','finish','continue_w','resume_research'}
    assert guidance.DELIVERY_JUDGMENT not in task['role_contract']
    assert guidance.DELIVERY_JUDGMENT not in prompt+instruction
    assert prompt.count(guidance.DELIVERY_HIGH_LEVERAGE_GAPS)==1
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE not in prompt+instruction
    assert ('Return work when a demonstrated material defect, unresolved primary-objective gap, or flagged '
        'high-leverage ambiguity admits a feasible check or fix') in task['role_contract']
    assert 'within the original remaining budget and permissions' in task['role_contract']
    assert 'Blocked gaps or unused budget alone do not warrant reopening.' in task['role_contract']
    assert task['role_contract']==first['role_purpose_instruction']
    # Final A whitelist: the reviewed W conclusion is the direct parent, so its
    # duplicate preview, unusable capabilities and generic graph prose are omitted.
    assert task['parents'][0]['limitations'] and 'research_preview' not in task['lineage']
    assert not {'configured_delivery','formal_review_capability','audit_capability','source_restrictions',
        'public_root'}&task.keys()
    assert not {'relationships','access','implementation_options'}&task['lineage'].keys()
    assert task['lineage']['indexes']['nodes'] and len(set(task['lineage']['indexes'].values()))==len(task['lineage']['indexes'])
    originals={path:path.read_bytes() for path in (root/'jobs/002.json',c.workspace(root,2)/'science-task.json')}
    assert reviewed(root,2,1,0)==first
    assert all(path.read_bytes()==data for path,data in originals.items())
    finish(root,2,'A',[1],action=action)
    if action=='continue_w':
        correction=c.build_job(root,3,'W',[2],
            evidence_return=delivery_review.make('delivery_correction',2,1))
        task=c.read(c.workspace(root,3)/'science-task.json')
        correction_prompt,_,schema=native.render_scientific_request(correction,task,{},
            backend_name=backend_name,instruction_transport='prompt')
        assert correction_prompt.count('exact call ID and frozen code version')==1
        assert guidance.purpose(correction)=='delivery_correction'
        assert set(schema['properties']['stage_intent']['enum'])=={'continue','handoff','decision'}
        assert schema['properties']['search_plan']==dict(type='null')
        correction_return(root,correction)
    else:
        finish(root,3,'W',[1,2],stage_intent='decision')
    final=reviewed(root,4,3,int(action=='continue_w'))
    task=c.read(c.workspace(root,4)/'science-task.json')
    prompt,instruction,schema=native.render_scientific_request(final,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert 'evidence_return' not in task
    assert {'scientific_result','limitations'}<=set(schema['required'])
    assert guidance.DELIVERY_JUDGMENT not in task['role_contract']
    expected={'deliver','finish','resume_research'}|({'continue_w'} if action=='resume_research' else set())
    assert set(schema['properties']['next_action']['enum'])==expected
    assert prompt.count(guidance.DELIVERY_REASSESSMENT_CONVERGENCE)==1
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS not in prompt+instruction
    if action=='resume_research':
        assert final['evidence_return']['corrections_used']==0
        assert final['assessment_handoff']['reassessment']['previous_a']['next_action']==action


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('same_context',[False,True])
@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_delivery_return_packet_binds_exact_request_and_current_correction(tmp_path,backend_name,same_context,action):
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    reviewed(root,2,1,0)
    finish(root,2,'A',[1],action=action,text='Observation '*400,
        limitations=['Retained fixture caveat'])
    source=c.read(c.host_record(c.workspace(root,2))/'science-output.json')
    options=dict(evidence_return=delivery_review.make('delivery_correction',2,1)) if action=='continue_w' else {}
    job=c.build_job(root,3,'W',[1,2],**options)
    task=c.read(c.workspace(root,3)/'science-task.json')
    originals={path:path.read_bytes() for path in (root/'jobs/003.json',
        c.workspace(root,3)/'science-task.json',c.host_record(c.workspace(root,2))/'science-output.json')}
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert 'worker_continuity_version' not in job
    assert advice['decision_request']==source['decision_request']
    assert advice['limitations']==source['limitations']
    assert advice.get('limitations_omitted_count',0)==0
    assert advice['role']=='A'
    assert advice['conclusion']=='inputs/parents/002/conclusion.json'
    assert advice['next_action']==action
    assert advice['scientific_result_truncated'] is True
    # Delivery rework retains the real assessor and accepted history navigation.
    assert task['lineage']['indexes']['nodes']
    binding=job['worker_continuation']
    assert (binding['version'],binding['requester_step'],binding['advice_step'])==(1,1,2)
    intent=dict(context_mode='same_context' if same_context else 'new_context',
        worker_continuation=dict(version=1,requester_step=1,advice_step=2,
            mode='resume_requested' if same_context else 'new_context',
            fallback_reason=None if same_context else 'fixture_fresh'))
    prompt,instruction,schema=native.render_scientific_request(job,task,intent,
        backend_name=backend_name,instruction_transport='developer' if backend_name=='codex' else 'prompt',
        resume_session_accepted=same_context,
        execution_interface=dict(capabilities={},result_protocol='local-result-v1'),managed_command=['experiment'])
    wire=prompt+'\n'+instruction
    if same_context:
        pane=json.loads(next(line.removeprefix('Consultation advice: ') for line in prompt.splitlines()
            if line.startswith('Consultation advice: ')))
        rules=json.loads(next(line.removeprefix('Current response rules; scope binds: ')
            for line in wire.splitlines()
            if line.startswith('Current response rules; scope binds: ')))
        assert 'stage_response' in rules
    else:
        brief=json.loads(next(line.removeprefix('Task: ') for line in prompt.splitlines()
            if line.startswith('Task: ')))
        pane=next(row for row in brief['parents'] if row.get('relation')=='consultation_advice')
    assert pane['decision_request']==source['decision_request']
    repair=guidance.WORKER_DELIVERY_OWNER_RETURN_REPAIR
    assert pane.get('repair_guidance')==(repair if action=='resume_research' else None)
    assert wire.count(repair)==(action=='resume_research')
    assert 'repair_guidance' not in advice
    assert all(path.read_bytes()==data for path,data in originals.items())
    assert pane['conclusion']==advice['conclusion']
    assert pane['artifacts']==advice['artifacts']
    execution,_=json.JSONDecoder().raw_decode(next(line.removeprefix('Execution: ') for line in prompt.splitlines()
        if line.startswith('Execution: ')))
    if action=='continue_w':
        assert execution['frozen_mechanisms']==[]
        assert prompt.count('no frozen mechanism for new execution')==1
        assert set(schema['properties']['stage_intent']['enum'])=={'continue','handoff','decision'}
        assert schema['properties']['search_plan']==dict(type='null')
    else:
        assert {'decision','review'}<=set(schema['properties']['stage_intent']['enum'])
        assert 'decision=submit your final deliverable' in wire
        assert 'review=scoped A advice' in wire
        assert 'require a nonblank consultation_question' in wire
        assert guidance.DELIVERY_CANDIDATE_COMPARISON in pane['repair_guidance']
        for text in ('each decision_request criterion against the original requirement',
                'evidence or a concrete limitation', 'Reuse adequate retained evidence',
                'exact candidate and relevant conditions',
                'Preserve the exact eligible pre-return candidate as the baseline',
                'Weak proxies or unvalidated label tests alone are insufficient',
                'Resolved criteria do not warrant repeated confirmation',
                'Continue within the existing scope',
                'likely to materially change candidate selection, implementation or a core conclusion',
                'original remaining budget and permissions',
                'registered self-contained result with exact evidence and limits',
                'or report why none is deliverable',
                'adverse results, timeouts and untested concerns'):
            assert text in pane['repair_guidance']
        for field in ('output_repair','work_repair'):
            repair_intent=dict(intent,**{field:OutputRepairRequired('fixture','Preserve the original result.').request()})
            repair_prompt,repair_instruction,_=native.render_scientific_request(job,task,repair_intent,
                backend_name=backend_name,instruction_transport='developer' if backend_name=='codex' else 'prompt',
                resume_session_accepted=same_context)
            assert repair not in repair_prompt+repair_instruction


def test_delivery_advice_fallback_preserves_long_request_from_loaded_exact_parent():
    request=dict(decision='mechanism',question='Q'*2048,change_criterion='C'*4096)
    parent=dict(step=2,role='A',research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review',1,0))
    ref=dict(path='inputs/parents/002/conclusion.json',size_bytes=1)
    source=dict(facts=dict(job=parent),public=dict(scientific_result='Retained advice',
        limitations=[],next_action='resume_research',decision_request=request),
        member=dict(navigation=dict(path='002/index.json')))
    job=dict(step=3,role='W',worker_continuity_version=2,research_strategy_version=3,
        direct_refs=[ref],direct_entry_points=[dict(path='inputs/parents/002/artifacts/evidence.csv')])
    view=c._parent_view(job,ref,source=source)
    assert 'worker_continuation' not in job
    assert view['decision_request']==request
    assert view['evidence']==job['direct_entry_points']
    assert view['artifacts']=='inputs/parents/002/artifacts'
    assert view['relation']=='consultation_advice'
    assert view['role']=='A' and view['conclusion']==ref['path']
    assert view['next_action']=='resume_research'
    assert view['scientific_result']=='Retained advice'
    owner=c._parent_view(dict(job,worker_delivery_owner=True),ref,source=source)
    assert owner==view
    wrong=c._parent_view(dict(job,step=4),ref,source=source)
    assert 'decision_request' not in wrong and 'relation' not in wrong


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
    prompt,_,_=native.render_scientific_request(job,c.response_instructions(job),dict(output_repair=repair),
        backend_name='codex',instruction_transport='prompt')
    assert repair['diagnostic'] in prompt
    corrected=dict(decision=decision_kind,question='Which retained observation changes readiness?',
        change_criterion='A supported gap changes acceptance')
    original=tmp_path/'science-output.json'
    c.write(original,dict(value,decision_request=corrected))
    repaired=c.science_payload(original,'A',**c.response_options(job))
    assert decision.require_request(job,repaired)==corrected
    assert {key:item for key,item in repaired.items() if key!='decision_request'}=={
        key:item for key,item in value.items() if key!='decision_request'}


@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_retained_review_packets_stay_frozen_while_current_route_is_disclosed(tmp_path,monkeypatch,backend_name):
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
            value['delivery_selection']='Frozen review fixture: one bounded correction only.'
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
    current_rule=c.response_instructions(job)['delivery_selection']
    prompt,_,projected=native.render_scientific_request(job,task,{},backend_name=backend_name,instruction_transport='prompt')
    assert prompt.count(json.dumps(current_rule,ensure_ascii=False))==1
    assert task['delivery_selection'] not in prompt
    assert 'resume_research' in projected['properties']['next_action']['enum']
    assert projected==schema(job['role'],job['handoff_protocol'],'selection' in job,**c.response_options(job))
    assert task==c.read(work/'science-task.json')
    assert all(path.read_bytes()==data for path,data in originals.items())


@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_retained_worker_packet_transports_only_current_stage_rule_delta(tmp_path,backend_name):
    job=dict(role='W',step=1,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'])
    task=c.response_instructions(job)
    current_rule=task['stage_response']
    prefix=c.STAGE_INTENT_HEADER
    assert current_rule.startswith(prefix)
    delta=current_rule[len(prefix):].strip()
    assert delta
    task['stage_response']=prefix
    path=tmp_path/'science-task.json'
    c.write(path,task)
    original=path.read_bytes()
    prompt,_,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    # The role-wide memory rule travels once in the standing W rules; the
    # task-specific remainder of the delta is the appended stage rule.
    assert prompt.count(c.RESEARCH_MEMORY_RULE)==1
    assert prompt.count('stage_response: '+delta.replace(c.RESEARCH_MEMORY_RULE+'\n',''))==1
    assert prefix not in prompt
    assert schema==c.result_schema(job['role'],job['handoff_protocol'],False,**c.response_options(job))
    assert task==c.read(path)
    assert path.read_bytes()==original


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
    final_report=guidance.final_report()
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
@pytest.mark.parametrize('scope,owner',[
    ('ordinary',False),('research',False),('review',False),('unknown_review',False),
    ('reassessment',False),('correction',False),('protected',False),
    ('research',True),('correction',True)])
@pytest.mark.parametrize('repair',[False,True])
def test_current_fixed_contract_with_enabled_fields_keeps_existing_bound(tmp_path,backend_name,scope,owner,repair):
    role='W' if scope in {'research','correction'} else 'A'
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,advisory_scope_version=1,
        native_role_instruction=(guidance.WORKER_DELIVERY_OWNER if owner else guidance.ADVISORY_WORKER_FIRST)[role],
        formal_review_version=1)
    if owner:job['worker_delivery_owner']=True
    if scope in {'review','unknown_review','reassessment','correction'}:
        job['evidence_return']=delivery_review.make('delivery_correction' if role=='W' else 'delivery_review',
            1 if scope=='review' else 2,0 if scope in {'review','unknown_review'} else 1)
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
def test_exhausted_ordinary_a_notice_is_bounded(version):
    job=dict(role='A',research_strategy_version=version,advisory_scope_version=1)
    text=budget_notice.closeout_notice(job,{},dimension='token',target_reached=False,
        shared_reached=True,shared_exhausted=True)['text']
    assert len(text.encode())<=200


@pytest.mark.process_e2e
@pytest.mark.parametrize('scope,used,exhausted,final_return,expected_actions',[
    ('delivery_review',0,False,False,{'deliver','finish','resume_research','continue_w'}),
    ('delivery_review',1,False,False,{'deliver','finish','resume_research'}),
    ('delivery_review',0,True,False,{'deliver','finish'}),
    ('delivery_review',1,True,False,{'deliver','finish'}),
    ('delivery_correction',1,False,False,set()),
    ('delivery_correction',1,True,False,set()),
    ('delivery_review',0,False,True,set())])
def test_scoped_notice_survives_actual_staged_stdlib_hook(tmp_path,scope,used,exhausted,final_return,expected_actions):
    job=dict(role='A' if scope=='delivery_review' else 'W',step=3,research_strategy_version=3,advisory_scope_version=1,
        evidence_return=delivery_review.make(scope,2,used))
    alert=budget_notice.closeout_notice(job,{},dimension='token',target_reached=True,
        shared_reached=exhausted,shared_exhausted=exhausted,final_return=final_return)
    assert len(alert['text'].encode())<=200
    action_tokens=set().union(*c.ACTIONS.values())|{'resume_research','audit'}
    assert set(re.findall(r'\b[a-z][a-z_]*\b',alert['text']))&action_tokens==expected_actions
    assert not budget_notice.ordinary_worker(job,{},final_return=final_return)
    assert alert['cause']==('shared' if exhausted else 'node')
    c.write(tmp_path/'work/budget-status.json',dict(scope=budget_notice.SCOPE,updated_at_unix=123.,
        inflight_usage_unknown=True,target_state='reached',closeout_notices=dict(token=alert)))
    script=budget_notice.stage_helper(tmp_path)
    result=subprocess.run([sys.executable,'-I',str(script),'--work',str(tmp_path),'--attempt','0'],
        input='{}',text=True,capture_output=True,timeout=5)
    assert result.returncode==0,result.stderr
    value=json.loads(result.stdout)
    assert value['hookSpecificOutput']['additionalContext']==alert['text']
    assert budget_notice.hook_output(tmp_path,1) is None


def test_final_reassessment_parent_carries_prior_final_request_and_result():
    request=dict(decision='candidate',question='Does the bounded check close the gap?',
        change_criterion='The retained check meets the original tolerance.')
    prior=dict(step=2,role='A',research_strategy_version=3,evidence_return=delivery_review.make('delivery_review',1,0))
    ref=dict(path='inputs/parents/002/conclusion.json',size_bytes=1)
    source=dict(facts=dict(job=prior),public=dict(scientific_result='Prior final assessment',
        limitations=['Retained caveat'],next_action='continue_w',decision_request=request),
        member=dict(navigation=dict(path='nodes/fixture/002/index.json')))
    job=dict(step=4,role='A',research_strategy_version=3,direct_refs=[ref],direct_entry_points=[],
        evidence_return=delivery_review.make('delivery_review',3,1))
    view=c._parent_view(job,ref,source=source)
    assert view['scientific_result']=='Prior final assessment' and view['next_action']=='continue_w'
    assert view['decision_request']==request and view['limitations']==['Retained caveat']
    ordinary=c._parent_view(dict(job,evidence_return=None),ref,source=source)
    assert 'decision_request' not in ordinary and 'scientific_result' not in ordinary


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('frozen_contract',['current','coverage_only','legacy','partial'])
def test_review_coverage_has_one_owner_and_legacy_contracts_keep_route_guidance(backend_name,frozen_contract):
    job=dict(role='A',step=2,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,evidence_return=delivery_review.make('delivery_review',1,0),
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'])
    contract=guidance.role_contract(job)
    if frozen_contract!='current':
        contract=contract.replace(guidance.DELIVERY_REPAIR_CRITERION,'')
    if frozen_contract in {'legacy','partial'}:
        contract=contract.replace(guidance.DELIVERY_REVIEW_COVERAGE,
            'Inspect the highest-risk independent requirements. ' if frozen_contract=='partial' else '')
    job['role_purpose_instruction']=contract
    objective='inputs/global/objective.md'
    job.update(goal_text='Verify the candidate.',global_materials=[dict(path=objective)])
    task={**c.response_instructions(job),'global':dict(objective=objective)}
    originals=json.loads(json.dumps(dict(job=job,task=task)))
    fallback='Before returning work, use available review time'
    assert (fallback in task['delivery_selection'])==(frozen_contract in {'legacy','partial'})
    assert task['role_contract']==contract
    transport='developer' if backend_name=='codex' else 'prompt'
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport=transport)
    rendered=instruction+'\n'+prompt if transport=='developer' else prompt
    assert rendered.count('Do not stop at the first flaw')==(frozen_contract in {'current','coverage_only'})
    assert rendered.count(fallback)==(frozen_contract in {'legacy','partial'})
    assert rendered.count(guidance.DELIVERY_REPAIR_CRITERION)==(frozen_contract=='current')
    assert 'Combine prioritized findings' in rendered or 'state uncovered scopes' in rendered
    assert dict(job=job,task=task)==originals


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('scope',['review','unknown_review','reassessment','gate_closed','ordinary','consultation','formal','research','correction','protected','closeout'])
def test_repair_criterion_advice_is_frozen_only_for_final_delivery_review(monkeypatch,backend_name,scope):
    role='W' if scope in {'research','correction'} else 'A'
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role])
    if scope in {'review','unknown_review','reassessment','gate_closed','correction'}:
        job['evidence_return']=delivery_review.make('delivery_correction' if role=='W' else 'delivery_review',
            1 if scope=='review' else 2,0 if scope in {'review','unknown_review'} else 1)
    if scope=='unknown_review':
        # Consultation boundaries or bounded lineage traversal may leave only current_w.
        job['assessment_handoff']=dict(current_w='inputs/parents/002/conclusion.json')
    if scope=='gate_closed':
        monkeypatch.setattr(delivery_review,'rework_reason',lambda *args,**kwargs:'delivery_review_rework_window')
    if scope=='consultation':job['purpose']='worker_consultation'
    if scope=='formal':job['formal_review']=True
    if scope=='protected':job.update(purpose='closeout',final_only=True,delivery_sources=dict(items=[{}]))
    if scope=='closeout':job.update(purpose='closeout',delivery_sources=dict(items=[{}]))
    contract=guidance.role_contract(job)
    job['role_purpose_instruction']=contract
    objective='inputs/global/objective.md'
    job.update(goal_text='Verify the candidate.',global_materials=[dict(path=objective)])
    task={**c.response_instructions(job),'global':dict(objective=objective)}
    if scope=='formal':task['review_instruction']='Judge the retained formal subject.'
    transport='developer' if backend_name=='codex' else 'prompt'
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport=transport)
    advice=guidance.DELIVERY_REPAIR_CRITERION
    for principle in ('original requirement and exact evidence',
            'witnesses meet stated input preconditions',
            'Prioritize valid known-control or hard-requirement failures, unresolved primary-objective gaps and high-leverage ambiguities',
            'in one decision_request with feasible, decision-changing checks',
            'feasible, decision-changing checks',
            'State what outcome would change the decision',
            'keep limits explicit', 'W explains dismissed or open concerns'):
        assert principle in advice
    expected=scope in {'review','unknown_review','reassessment'}
    assert contract.count(advice)==expected
    if expected:
        assert 'Verify decisive results and primary-objective failure modes where permitted.' in contract
        assert 'Blocked gaps or unused budget alone do not warrant reopening.' in contract
        assert 'finish if none is usable' in contract
    rendered=instruction+'\n'+prompt if transport=='developer' else prompt
    assert rendered.count(advice)==expected
    continuation=('Return work when a demonstrated material defect, unresolved primary-objective gap, or flagged '
        'high-leverage ambiguity admits a feasible check or fix that could change selection, delivery or '
        'a core conclusion within the original remaining budget and permissions, including preparation, '
        'execution, reporting and independent reassessment. ')
    assert contract.count(continuation)==expected
    assert rendered.count(continuation)==expected
    assert contract.count(guidance.RELATIVE_TARGET_GUIDANCE)==expected
    if role=='A':
        assert rendered.count(guidance.RELATIVE_TARGET_GUIDANCE)==expected
    open_gap=('Prefer returning over accepting an avoidable primary-objective loss or unexamined bottleneck; '
        'skip non-material polish.')
    assert contract.count(open_gap)==expected
    assert rendered.count(open_gap)==expected
    no_reopen='Blocked gaps or unused budget alone do not warrant reopening.'
    assert contract.count(no_reopen)==expected
    assert rendered.count(no_reopen)==expected
    if scope=='gate_closed':
        assert 'The control-plane rework gate is closed' in contract
    comparison=guidance.DELIVERY_CANDIDATE_COMPARISON
    for principle in ('Preserve the exact eligible pre-return candidate as the baseline',
            'Replace it only for a demonstrated primary-objective gain under comparable conditions',
            'or a verified fix of a material hard-requirement defect',
            'Justify tradeoffs from evidence',
            'Weak proxies or unvalidated label tests alone are insufficient',
            'Candidate ranking alone does not settle whether feasible work remains',
            'Unavailable comparisons remain unknown'):
        assert principle in comparison
    comparing=scope in {'review','unknown_review','reassessment','gate_closed','protected','closeout'}
    assert contract.count(comparison)==comparing
    assert rendered.count(comparison)==comparing
    if role=='A':
        for principle in ('Start with the original requirements',
                'proposed witnesses meet the stated input preconditions',
                'eligible candidates under comparable conditions',
                'cite the requirement, evidence and an actionable check',
                'An observation compatible with competing explanations does not resolve them'):
            assert (principle in rendered)==(scope!='formal')
    initial=guidance.DELIVERY_HIGH_LEVERAGE_GAPS
    repeat=guidance.DELIVERY_REASSESSMENT_CONVERGENCE
    assert initial.startswith('On the initial review, ')
    assert 'missing decision-changing evidence' in initial
    assert 'over confirming supported criteria' in initial
    assert ('Missing hidden labels or references do not excuse flagged high-leverage ambiguities, '
        'unexamined runtime bottlenecks, systematic slice errors or single-pass recall blind spots when '
        'a budget-feasible check could change the outcome.') in initial
    assert ('Focus independent checks on failure modes most likely to reverse delivery; '
        'state unresolvable uncertainty as a limitation.') in initial
    for fact in ('close requested criteria',
            'When the candidate changed from the pre-return baseline, independently verify the affected primary objectives and prior witnesses where permitted instead of relying on static inspection alone.',
            'conflict with an original requirement', 'outcome could change the decision'):
        assert fact in repeat
    # Only an original source at step 1 proves there could not have been a prior A.
    assert contract.count(initial)==(scope=='review')
    assert rendered.count(initial)==(scope=='review')
    # The immutable bounded-correction return also identifies a repeat without a handoff.
    assert contract.count(repeat)==(scope=='reassessment')
    assert rendered.count(repeat)==(scope=='reassessment')
    neutral=guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE
    assert contract.count(neutral)==(scope=='unknown_review')
    assert rendered.count(neutral)==(scope=='unknown_review')
    assert 'unavailable prior results are unknown' in neutral
    assert 'Review phase is unknown.' not in rendered


@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_retained_unknown_phase_contract_is_rendered_without_regeneration(backend_name):
    job=dict(role='A',step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,evidence_return=delivery_review.make('delivery_review',2,0),
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'])
    legacy_phase=('Review phase is unknown. '+guidance.DELIVERY_HIGH_LEVERAGE_GAPS
        +guidance.DELIVERY_REASSESSMENT_CONVERGENCE)
    contract=guidance.role_contract(job,review_phase='unknown').replace(
        guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE,legacy_phase)
    job['role_purpose_instruction']=contract
    objective='inputs/global/objective.md'
    job.update(goal_text='Verify the candidate.',global_materials=[dict(path=objective)])
    task={**c.response_instructions(job),'global':dict(objective=objective)}
    originals=json.loads(json.dumps(dict(job=job,task=task)))
    transport='developer' if backend_name=='codex' else 'prompt'
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport=transport)
    rendered=instruction+'\n'+prompt if transport=='developer' else prompt
    assert task['role_contract']==contract
    assert rendered.count(legacy_phase)==1
    assert guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE not in rendered
    assert dict(job=job,task=task)==originals


@pytest.mark.parametrize('corrections_used',[0,1])
@pytest.mark.parametrize('reassessment',[False,True])
def test_explicit_unknown_review_phase_overrides_legacy_reassessment_hints(corrections_used,reassessment):
    job=dict(role='A',step=4,research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review',3,corrections_used),
        assessment_handoff=dict(reassessment=reassessment))
    contract=guidance.role_contract(job,review_phase='unknown')
    assert guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE in contract
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS not in contract
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE not in contract
    legacy=guidance.role_contract(job)
    assert (guidance.DELIVERY_REASSESSMENT_CONVERGENCE in legacy)==bool(corrections_used or reassessment)


def test_worker_and_extraction_guidance_prioritize_decision_changing_evidence():
    for policy in (guidance.ADVISORY_WORKER_FIRST,guidance.WORKER_DELIVERY_OWNER):
        worker=policy['W']
        assert worker.count(guidance.RELATIVE_TARGET_GUIDANCE)==1
        assert 'distinguishing test' in worker
        assert 'candidate selection, implementation or a core conclusion' in worker
        assert 'Reuse adequate evidence' in worker
        assert 'Stop when no feasible work' in worker
        assert 'original remaining budget and permissions' in worker
    for criterion in ('beating a naive or slower baseline shows only that gain',
            'Quantify the dominant remaining error or runtime bottleneck',
            'evidence suggests material headroom',
            'feasible check or stronger route within budget could change the decision',
            'Otherwise report the uncertainty'):
        assert criterion in guidance.RELATIVE_TARGET_GUIDANCE
    assert sum(len(v.encode()) for v in guidance.ADVISORY_WORKER_FIRST.values())<=guidance.MAX_BYTES-200
    ret=guidance.extraction_return(2,1)
    assert 'precision' in ret and 'reported numbers and units' in ret
    assert 'and check recall for omissions when the extraction used a lossy or single-pass scan (such as OCR)' in ret
    assert 'material omissions' in ret and 'affect the next decision' in ret


def test_worker_stage_rule_keeps_response_deliverables_and_scoped_direction_question():
    job=dict(role='W',step=1,research_strategy_version=3,advisory_scope_version=1,worker_delivery_owner=True)
    stage=c.response_instructions(job)['stage_response']
    for fact in ('decision=submit your final deliverable.',
            'registered, self-contained candidate and intended use',
            'cite exact originals, comparisons, conditions and metric computation to reproduce key claims',
            'State gaps and limits; if none is deliverable, report why.',
            'Put scoped advice questions in consultation_question.',
            'review=scoped A advice'):
        assert fact in stage
    assert 'final A' not in stage
    legacy_stage=c.response_instructions(dict(job,worker_delivery_owner=False))['stage_response']
    for fact in ('preferred candidate and intended use','decisive comparisons with conditions and metrics',
            'open concerns with exact evidence','what would change your next step',
            'put the concrete gap in consultation_question','review=scoped A advice',
            'For whole-package delivery readiness, use decision even with unresolved concerns',
            'scientific_result and limitations'):
        assert fact in legacy_stage
    assert 'concrete high-leverage ambiguities and single-pass recall gaps' in guidance.WORKER_DELIVERY_OWNER['W']
    assert 'final A' not in guidance.WORKER_DELIVERY_OWNER['W']
    assert 'For decision or abandoning a direction' not in stage
    assert 'Before abandoning a direction' in guidance.ADVISORY_WORKER_FIRST['W']


def empty_catalogue_job():
    objective='inputs/global/objective.md'
    return dict(role='A',step=2,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'],
        evidence_return=delivery_review.make('delivery_review',1,0),
        selection=dict(version=2,normal_step=2),
        history=dict(view=dict(candidates=dict(candidate_count=0,count=0,coverage='partial'))),
        configured_delivery=dict(configured=True,effect_scope='Export the exact retained package.'),
        goal_text='Assess the retained package.',global_materials=[dict(path=objective)])


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('corrections_used',[0,1])
def test_exact_empty_pre_delivery_catalogue_explains_registration_gap_without_changing_frozen_packet(
        tmp_path,backend_name,corrections_used):
    job=empty_catalogue_job()
    job['evidence_return']=delivery_review.make('delivery_review',1,corrections_used)
    task={**c.response_instructions(job),'global':dict(objective=job['global_materials'][0]['path'])}
    path=tmp_path/'science-task.json';c.write(path,task);original=path.read_bytes()
    frozen=json.loads(json.dumps(dict(job=job,task=task)))
    transport='developer' if backend_name=='codex' else 'prompt'
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport=transport)
    view=json.loads(next(line.removeprefix('Delivery catalogue: ') for line in prompt.splitlines()
        if line.startswith('Delivery catalogue: ')))
    assert view['registered_candidate_count']==0
    assert view['declared_delivery']==job['configured_delivery']
    assert (prompt+'\n'+instruction).count(guidance.EMPTY_DELIVERY_CATALOGUE)==1
    for fact in ('exact retained artifact and call evidence in decision_request','declared delivery workflow',
            'artifacts/result.json needs matching outputs.path and candidates[].artifact','permitted packaging-only',
            'without rerunning science or editing sealed originals','keep missing evidence explicit',
            'Finish remains valid'):
        assert fact in view['guidance']
    expected={'deliver','finish','resume_research'}|({'continue_w'} if corrections_used==0 else set())
    assert set(schema['properties']['next_action']['enum'])==expected
    assert dict(job=job,task=task)==frozen and path.read_bytes()==original


@pytest.mark.parametrize('count',[None,False,0.0,-1,1,'0','missing'])
def test_empty_preview_does_not_establish_empty_catalogue(count):
    job=empty_catalogue_job()
    if count=='missing':job['history']['view']['candidates'].pop('candidate_count')
    else:job['history']['view']['candidates']['candidate_count']=count
    assert native._empty_delivery_catalogue_view(job,dict(delivery_comparison=dict(rows=[]))) is None


def test_empty_catalogue_uses_bound_count_and_preserves_unavailable_or_conflicting_evidence():
    job=empty_catalogue_job()
    job['selection']['candidate_count']=None
    assert native._empty_delivery_catalogue_view(job,{}) is None
    job['selection']['candidate_count']=0
    assert native._empty_delivery_catalogue_view(job,{})['registered_candidate_count']==0
    job['history']['view']['candidates']['coverage']='unavailable'
    assert native._empty_delivery_catalogue_view(job,{}) is None
    job['history']['view']['candidates']['coverage']='partial'
    assert native._empty_delivery_catalogue_view(job,dict(delivery_comparison=dict(rows=[dict(candidate_id='exact')]))) is None
    job['selection']['normal_step']=1
    assert native._empty_delivery_catalogue_view(job,{}) is None


@pytest.mark.parametrize('declaration',[None,{},dict(configured=False),dict(configured=None),dict(configured='true')])
def test_empty_catalogue_requires_explicit_configured_delivery(declaration):
    job=empty_catalogue_job()
    if declaration is None:job.pop('configured_delivery')
    else:job['configured_delivery']=declaration
    assert native._empty_delivery_catalogue_view(job,{}) is None


@pytest.mark.parametrize('field',['candidate_count','count'])
@pytest.mark.parametrize('count',[None,False,1])
def test_empty_catalogue_rejects_conflicting_or_unknown_explicit_summary_counts(field,count):
    job=empty_catalogue_job();job['selection']['candidate_count']=0
    job['history']['view']['candidates'][field]=count
    assert native._empty_delivery_catalogue_view(job,{}) is None


@pytest.mark.parametrize('scope',['ordinary','consultation','formal','protected','final_return','output_repair'])
@pytest.mark.parametrize('backend_name',['codex','protocol'])
def test_empty_catalogue_feedback_does_not_expand_other_assessment_scopes(backend_name,scope):
    job=empty_catalogue_job();intent={}
    if scope in {'ordinary','consultation','formal','protected'}:job.pop('evidence_return')
    if scope=='consultation':job['purpose']='worker_consultation'
    if scope=='formal':job['formal_review']=True
    if scope=='protected':job.update(final_only=True,purpose='closeout',delivery_sources=dict(items=[]))
    if scope=='output_repair':intent['output_repair']=OutputRepairRequired('example','Keep original science.').request()
    task={**c.response_instructions(job),'global':dict(objective=job['global_materials'][0]['path'])}
    if scope=='formal':task['review_instruction']='Review the exact formal subject.'
    prompt,instruction,_=native.render_scientific_request(job,task,intent,backend_name=backend_name,
        instruction_transport='developer' if backend_name=='codex' else 'prompt',final_return=scope=='final_return')
    assert 'Delivery catalogue: ' not in prompt
    assert guidance.EMPTY_DELIVERY_CATALOGUE not in prompt+instruction


@pytest.mark.parametrize('local_result',[True,False])
def test_worker_candidate_example_matches_optional_local_result_schema_and_registers_exact_artifact(tmp_path,local_result):
    from scidiscovery.operations.execution import LOCAL_RESULT_PROTOCOL
    from scidiscovery.research_loop import experiments as e, generic_results
    from scidiscovery.research_loop.local_experiments import LocalExecution
    protocol=LOCAL_RESULT_PROTOCOL if local_result else 'other-result-v1'
    interface=dict(capabilities={},result_protocol=protocol,public_capabilities=[dict(key='task_container',
        schema_id='scidiscovery.task-container.v1',kind='execution',payload_schema_version=1,
        media_type='application/json',public_summary=dict(optional_result=dict(path='artifacts/result.json',
            protocol=protocol)))])
    binding=native._execution_request_binding(dict(role='W'),{},interface,['exp'],None,None)
    text=binding.get('task_container','')
    marker='--register artifacts/<name>'
    if not local_result:
        assert marker not in text
        return
    assert marker in text and '--retain artifacts/<name>' in text
    assert 'static caller declaration' in text
    assert 'Listing an output alone does not register a candidate' in text
    declaration=e._build_cli_result_declaration(registers=['artifacts/package.tar'],retains=[],metrics=[],label=None)
    assert declaration==dict(version=1,metrics=[],outputs=[dict(path='artifacts/package.tar')],
        candidates=[dict(artifact='artifacts/package.tar')])
    result=LocalExecution.read_result(tmp_path,[dict(name='package.tar')],cli_declaration=declaration)
    candidates=generic_results.candidates([dict(call_id='call-1',scope=dict(step=1),status='known_success',
        result_protocol=protocol,completed=dict(retention='archived'),execution=dict(result=result),
        outputs=[dict(name='package.tar')])])
    assert len(candidates)==1 and candidates[0]['metric'] is None
    assert candidates[0]['evidence'][1]==dict(name='package.tar')


def test_local_result_guidance_requires_the_selected_adapter():
    from scidiscovery.operations.execution import LOCAL_RESULT_PROTOCOL
    interface=dict(executor='local_execution:command',capabilities={},result_protocol=LOCAL_RESULT_PROTOCOL)
    binding=native._execution_request_binding(dict(role='W'),{},interface,['exp'],None,None)
    assert '--register artifacts/<name>' in binding['result_declarations']
    assert '--experiment-dir' in binding['result_declarations']
    assert 'static caller declaration' in binding['result_declarations']
    custom=native._execution_request_binding(dict(role='W'),{},dict(interface,executor='custom:command'),['exp'],None,None)
    assert 'result_declarations' not in custom


def _phase_chain(steps):
    """Build pure sealed job/member maps for _delivery_review_phase tests."""
    sources, members = {}, {}
    for step, role, parents, extra in steps:
        job = dict(step=step, role=role, research_strategy_version=3,
            direct_refs=[dict(path=f'inputs/parents/{parent:03d}/conclusion.json') for parent in parents],
            **extra)
        seal_ref = {'path': f'seal-{step}'}
        sources[step] = dict(job=job, seal_ref=seal_ref, seal={})
        members[step] = dict(seal_ref=seal_ref, navigation={'path': f'nodes/goal/{step:03d}/index.json'})
    return sources, members


@pytest.mark.parametrize('consultant_role',['H','A','E'])
def test_delivery_review_phase_resolves_initial_across_consultations_handoffs_and_advisory(consultant_role):
    # W1 -> consultation(H/A/E) -> W3 -> handoff -> W4 -> ordinary advisory A5 -> W6 -> A7(delivery_review)
    sources, members = _phase_chain([
        (1, 'W', [], {}),
        (2, consultant_role, [1], dict(purpose='worker_consultation', evidence_return=dict(role='W', step=1))),
        (3, 'W', [1, 2], {}),
        (4, 'W', [3], {}),
        (5, 'A', [4], {}),
        (6, 'W', [4, 5], {}),
    ])
    job = dict(step=7, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 6, 0),
        direct_refs=[dict(path='inputs/parents/006/conclusion.json')])
    assert c._delivery_review_phase(job, sources=sources, members=members) == 'initial'
    contract = guidance.role_contract(job, review_phase='initial')
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS in contract
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE not in contract
    assert 'Review phase is unknown.' not in contract


def test_delivery_review_phase_resolves_initial_after_root_h():
    sources, members = _phase_chain([
        (1, 'H', [], {}),
        (2, 'W', [1], {}),
    ])
    job = dict(step=3, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 2, 0),
        direct_refs=[dict(path='inputs/parents/002/conclusion.json')])
    assert c._delivery_review_phase(job, sources=sources, members=members) == 'initial'


@pytest.mark.parametrize('mid_kind',['consultation','ordinary_a'])
def test_delivery_review_phase_resolves_reassessment_across_intervening_consultation_or_advisory(mid_kind):
    mid = ((4, 'E', [3], dict(purpose='worker_consultation', evidence_return=dict(role='W', step=3)))
        if mid_kind == 'consultation' else (4, 'A', [3], {}))
    sources, members = _phase_chain([
        (1, 'W', [], {}),
        (2, 'A', [1], dict(evidence_return=delivery_review.make('delivery_review', 1, 0))),
        (3, 'W', [1, 2], {}),
        mid,
        (5, 'W', [3, 4], {}),
    ])
    job = dict(step=6, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 5, 0),
        direct_refs=[dict(path='inputs/parents/005/conclusion.json')])
    assert c._delivery_review_phase(job, sources=sources, members=members) == 'reassessment'
    contract = guidance.role_contract(job, review_phase='reassessment')
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE in contract
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS not in contract
    assert 'Review phase is unknown.' not in contract


def test_delivery_review_phase_stays_unknown_on_fork_unlinked_detour_or_hop_limit():
    # Fork boundary on root W cannot prove absence of prior reviews before fork.
    sources, members = _phase_chain([(1, 'W', [], dict(fork_source=dict(step=1)))])
    job = dict(step=2, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 1, 0),
        direct_refs=[dict(path='inputs/parents/001/conclusion.json')])
    assert c._delivery_review_phase(job, sources=sources, members=members) == 'unknown'
    contract = guidance.role_contract(job, review_phase='unknown')
    assert guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE in contract
    assert 'Review phase is unknown.' not in contract
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS not in contract
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE not in contract
    assert guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE in guidance.role_contract(dict(job, fork_source={}))

    # Unlinked parent or hop_limit cutoff stays unknown.
    sources, members = _phase_chain([
        (1, 'W', [], {}),
        (2, 'W', [1], {}),
        (3, 'W', [2], {}),
    ])
    job3 = dict(step=4, role='A', research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 3, 0),
        direct_refs=[dict(path='inputs/parents/003/conclusion.json')])
    assert c._delivery_review_phase(job3, sources=sources, members=members, hop_limit=1) == 'unknown'
    sources[2]['job']['direct_refs'] = []
    assert c._delivery_review_phase(job3, sources=sources, members=members) == 'unknown'

    # Seal mismatch is rejected, never silently downgraded.
    members[3]['seal_ref'] = {'path': 'tampered'}
    with pytest.raises(ValueError, match='exact frozen history'):
        c._delivery_review_phase(job3, sources=sources, members=members)

    with pytest.raises(ValueError, match='Unsupported delivery review phase'):
        guidance.role_contract(job3, review_phase='invalid')


def test_build_job_freezes_exact_initial_and_reassessment_phases_across_consultations(tmp_path, monkeypatch):
    from scidiscovery.research_loop import controller, handoff_state
    from test_direct_input_bindings import direct_instance, stopped_seals
    from test_history_handoff import finish

    root, _ = direct_instance(tmp_path)
    stopped_seals(monkeypatch)
    # W1 -> A2(worker_consultation) -> W3(decision) -> A4(initial delivery_review)
    finish(root, 1, 'W', [], stage_intent='review', files={'obs.txt': 'v1'})
    r2 = controller._route(root, 1, 'W', handoff_state.read_sealed(root, 1),
        c.read_job(root / 'jobs/001.json'), None, None)
    job2 = c.build_job(root, 2, r2.role, list(r2.parents), instruction=r2.instruction,
        evidence_return=r2.evidence_return)
    finish(root, 2, 'A', list(r2.parents))
    r3 = controller._route(root, 2, 'A', handoff_state.read_sealed(root, 2), job2, r2.current_h, r2.current_w)
    c.build_job(root, 3, r3.role, list(r3.parents), instruction=r3.instruction,
        evidence_return=r3.evidence_return)
    finish(root, 3, 'W', list(r3.parents), stage_intent='decision', files={'obs.txt': 'v2'})
    r4 = controller._route(root, 3, 'W', handoff_state.read_sealed(root, 3),
        c.read_job(root / 'jobs/003.json'), r3.current_h, r3.current_w)
    job4 = c.build_job(root, 4, r4.role, list(r4.parents), instruction=r4.instruction,
        evidence_return=r4.evidence_return)
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS in job4['role_purpose_instruction']
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE not in job4['role_purpose_instruction']
    assert 'Review phase is unknown.' not in job4['role_purpose_instruction']
    frozen4 = (root / 'jobs/004.json').read_bytes()
    assert c.build_job(root, 4, r4.role, list(r4.parents), instruction=r4.instruction,
        evidence_return=r4.evidence_return) == job4
    assert (root / 'jobs/004.json').read_bytes() == frozen4

    # A4(resume_research) -> W5(review) -> A6(worker_consultation) -> W7(decision) -> A8(reassessment)
    finish(root, 4, 'A', list(r4.parents), action='resume_research')
    r5 = controller._route(root, 4, 'A', handoff_state.read_sealed(root, 4), job4, r4.current_h, r4.current_w)
    job5 = c.build_job(root, 5, r5.role, list(r5.parents), instruction=r5.instruction,
        evidence_return=r5.evidence_return)
    finish(root, 5, 'W', list(r5.parents), stage_intent='review')
    r6 = controller._route(root, 5, 'W', handoff_state.read_sealed(root, 5), job5, r5.current_h, r5.current_w)
    job6 = c.build_job(root, 6, r6.role, list(r6.parents), instruction=r6.instruction,
        evidence_return=r6.evidence_return)
    finish(root, 6, 'A', list(r6.parents))
    r7 = controller._route(root, 6, 'A', handoff_state.read_sealed(root, 6), job6, r6.current_h, r6.current_w)
    job7 = c.build_job(root, 7, r7.role, list(r7.parents), instruction=r7.instruction,
        evidence_return=r7.evidence_return)
    finish(root, 7, 'W', list(r7.parents), stage_intent='decision')
    r8 = controller._route(root, 7, 'W', handoff_state.read_sealed(root, 7), job7, r7.current_h, r7.current_w)
    job8 = c.build_job(root, 8, r8.role, list(r8.parents), instruction=r8.instruction,
        evidence_return=r8.evidence_return)
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE in job8['role_purpose_instruction']
    assert guidance.DELIVERY_HIGH_LEVERAGE_GAPS not in job8['role_purpose_instruction']
    assert 'Review phase is unknown.' not in job8['role_purpose_instruction']


@pytest.mark.parametrize('consultant_role',['H','A','E','ordinary_a'])
def test_v4_reassessment_retains_prior_delivery_request_across_consultation_without_candidate_diff(
        monkeypatch,consultant_role):
    extra = ({} if consultant_role == 'ordinary_a' else
        dict(purpose='worker_consultation', evidence_return=dict(role='W', step=3)))
    sources, members = _phase_chain([
        (1, 'W', [], {}),
        (2, 'A', [1], dict(evidence_return=delivery_review.make('delivery_review', 1, 0),
            scientific_response_fields=['decision_request'])),
        (3, 'W', [1, 2], {}),
        (4, 'A' if consultant_role == 'ordinary_a' else consultant_role, [3], extra),
        (5, 'W', [3, 4], {}),
    ])
    request = dict(decision='candidate', question='Which exact control distinguishes the gap? ' * 30,
        change_criterion='The original control changes delivery readiness. ' * 30)
    sources[1]['payload'] = dict(stage_intent='decision', candidate_nominations=dict(representatives=['old']))
    sources[2]['payload'] = dict(next_action='resume_research', scientific_result='An original gap remains.',
        limitations=['The candidate correspondence is unproven.'], decision_request=request)
    sources[4]['payload'] = dict(next_action='continue_w')
    sources[5]['payload'] = dict(stage_intent='decision', candidate_nominations=dict(representatives=['different']))
    job = dict(step=6, role='A', research_strategy_version=3, assessment_handoff_version=4,
        evidence_return=delivery_review.make('delivery_review', 5, 0),
        direct_refs=[dict(path='inputs/parents/005/conclusion.json')],
        history=dict(view=dict(indexes=dict(candidates='inputs/history/candidates/index.json'))))

    def no_inferred_diff(*args, **kwargs):
        raise AssertionError('A consultation return cannot imply candidate or authored-file correspondence')

    monkeypatch.setattr(c, '_assessment_comparison', no_inferred_diff)
    monkeypatch.setattr(c, '_assessment_authored_changes', no_inferred_diff)
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy={})
    reassessment = handoff['reassessment']
    prior = reassessment['previous_a']
    assert handoff['current_w'] == 'inputs/parents/005/conclusion.json'
    assert prior['step'] == 2 and prior['next_action'] == 'resume_research'
    assert prior['original'] == 'inputs/history/nodes/goal/002/science.json'
    assert prior['decision_request'] == dict(decision=request['decision'],
        question=request['question'].encode()[:512].decode(), question_truncated=True,
        change_criterion=request['change_criterion'].encode()[:768].decode(), change_criterion_truncated=True)
    assert reassessment['comparison']['status'] == 'unknown'
    assert 'authored_changes' not in reassessment


@pytest.mark.parametrize('broken',['worker_requester','advice_requester','request_binding','fork','prior_a_fork'])
def test_v4_reassessment_requires_exact_accepted_consultation_return_links(broken):
    sources, members = _phase_chain([
        (1, 'W', [], {}),
        (2, 'A', [1], dict(evidence_return=delivery_review.make('delivery_review', 1, 0))),
        (3, 'W', [1, 2], {}),
        (4, 'E', [3], dict(purpose='worker_consultation', evidence_return=dict(role='W', step=3))),
        (5, 'W', [3, 4], {}),
    ])
    if broken == 'worker_requester':
        sources[5]['job']['direct_refs'] = [dict(path='inputs/parents/004/conclusion.json')]
    elif broken == 'advice_requester':
        sources[4]['job']['direct_refs'] = []
    elif broken == 'request_binding':
        sources[4]['job']['evidence_return']['step'] = 1
    else:
        sources[3 if broken == 'fork' else 2]['job']['fork_source'] = {}
    job = dict(step=6, role='A', research_strategy_version=3, assessment_handoff_version=4,
        evidence_return=delivery_review.make('delivery_review', 5, 0),
        direct_refs=[dict(path='inputs/parents/005/conclusion.json')])
    assert c._assessment_handoff(job, sources=sources, members=members, policy={}) == dict(
        current_w='inputs/parents/005/conclusion.json')


@pytest.mark.parametrize('current,expected',[(20,True),(35,True),(36,False)])
def test_v4_reassessment_and_phase_share_the_bounded_direct_lineage_hop_limit(current,expected):
    steps = [
        (1, 'W', [], {}),
        (2, 'A', [1], dict(evidence_return=delivery_review.make('delivery_review', 1, 0))),
        (3, 'W', [1, 2], {}),
        (4, 'E', [3], dict(purpose='worker_consultation', evidence_return=dict(role='W', step=3))),
        (5, 'W', [3, 4], {}),
    ]
    steps.extend((step, 'W', [step - 1], {}) for step in range(6, current + 1))
    sources, members = _phase_chain(steps)
    sources[1]['payload'] = dict(stage_intent='decision')
    sources[2]['payload'] = dict(next_action='resume_research', scientific_result='Prior finding.')
    sources[current]['payload'] = dict(stage_intent='decision')
    job = dict(step=current + 1, role='A', research_strategy_version=3, assessment_handoff_version=4,
        evidence_return=delivery_review.make('delivery_review', current, 0),
        direct_refs=[dict(path=f'inputs/parents/{current:03d}/conclusion.json')])
    handoff = c._assessment_handoff(job, sources=sources, members=members, policy={})
    assert ('reassessment' in handoff) is expected
    assert c._delivery_review_phase(job, sources=sources, members=members) == (
        'reassessment' if expected else 'unknown')


@pytest.mark.parametrize('backend_name',['codex','pi'])
def test_built_cross_consultation_reassessment_carries_bounded_prior_request_and_frozen_original(
        tmp_path,backend_name):
    from scidiscovery.research_loop import accepted_prefix

    root = prepare(tmp_path, None, research_strategy_version=3)
    finish(root, 1, 'W', [], stage_intent='decision', files={'candidate.txt': 'before'})
    reviewed(root, 2, 1, 0)
    finish(root, 2, 'A', [1], action='resume_research')
    finish(root, 3, 'W', [1, 2], stage_intent='review')
    c.build_job(root, 4, 'A', [3], evidence_return=dict(role='W', step=3))
    finish(root, 4, 'A', [3])
    finish(root, 5, 'W', [3, 4], stage_intent='decision', files={'other-candidate.txt': 'after'})
    job = reviewed(root, 6, 5, 0)
    work = c.workspace(root, 6)
    task = c.read(work / 'science-task.json')
    prior = job['assessment_handoff']['reassessment']['previous_a']
    original = c.read_scientific_output(c.host_record(c.workspace(root, 2)) / 'science-output.json')
    assert 'assessment_handoff_version' not in job
    assert prior['step'] == 2
    assert prior['decision_request'] == original['decision_request']
    assert prior['original'].startswith('inputs/history/')
    prefix = accepted_prefix.for_job(job)
    member = accepted_prefix.member(root, prefix, prior['step'])
    assert prior['original'] == ('inputs/history/'
        + member['navigation']['path'].removesuffix('index.json') + 'science.json')
    public_path = accepted_prefix.visibility(root, prefix) / prior['original'].removeprefix('inputs/history/')
    seal = c.read(c.host_record(c.workspace(root, prior['step'])) / 'result-identity.json')
    assert public_path.samefile(seal['result_ref']['path'])
    public = c.read_scientific_output(public_path)
    assert public['decision_request'] == prior['decision_request']
    assert public['decision_request'] == original['decision_request']
    assert job['assessment_handoff']['reassessment']['comparison']['status'] == 'unknown'
    assert 'authored_changes' not in job['assessment_handoff']['reassessment']
    frozen = {path: path.read_bytes() for path in (root / 'jobs/006.json', work / 'science-task.json')}
    assert reviewed(root, 6, 5, 0) == job
    assert all(path.read_bytes() == value for path, value in frozen.items())
    prompt, instruction, _ = native.render_scientific_request(job, task, {}, backend_name=backend_name,
        instruction_transport='developer' if backend_name == 'codex' else 'prompt')
    for text in (json.dumps(task), prompt + '\n' + instruction):
        assert prior['original'] in text
        assert original['decision_request']['change_criterion'] in text
