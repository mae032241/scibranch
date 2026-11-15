"""Purpose-specific H/W/A requests; inert fixtures grant no scientific verdict."""
import json

import pytest

from scidiscovery.research_loop import contracts as c, guidance, native
from test_history_handoff import finish
from test_scientific_guidance import prepare


@pytest.mark.parametrize('backend_name', ['codex', 'protocol'])
def test_prepared_ordinary_assessment_answers_w_without_global_planning(tmp_path, backend_name):
    root=prepare(tmp_path)
    finish(root,1,'H',[],action='experiment')
    finish(root,2,'W',[1])
    job=c.build_job(root,3,'A',[1,2],instruction='Does the retained candidate support the delivery claim?')
    work=c.workspace(root,3)
    task=c.read(work/'science-task.json')
    original=(root/'jobs/003.json').read_bytes()
    contract=job['role_purpose_instruction']
    assert task['role_contract']==contract==guidance.role_contract(job)
    assert job['research_strategy_version']==3 and job['advisory_scope_version']==1
    assert guidance.advisory_assessment(job)
    assert 'Return next_action continue_w with decision_request null' in contract
    assert 'W then chooses whether to fix it' in contract
    assert 'It is not a work order and does not end the research' in contract
    assert 'delivery_selection' not in task
    assert c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']==['continue_w']
    assert not {'search_review','portfolio_review','final_coverage'} & set(job['scientific_response_fields'])
    assert not {'breadth_response','portfolio_response','final_coverage_response','portfolio_assessment'} & set(task)
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert 'Consultation:' not in prompt+instruction
    assert 'No dispositions/grants/main-line/candidate choice' not in prompt+instruction
    assert 'Complete the judgment you were asked for' in prompt
    assert contract not in prompt  # Already supplied exactly once in the frozen task.
    assert c.build_job(root,3,'A',[1,2],instruction=job['instruction'])==job
    assert (root/'jobs/003.json').read_bytes()==original


@pytest.mark.parametrize('scope,flags', [
    ('assessment', {}),
    ('worker_consultation', dict(purpose='worker_consultation')),
    ('formal_review', dict(formal_review=dict(subject='exact fixture'))),
    ('closeout', dict(purpose='closeout')),
    ('protected_closeout', dict(purpose='closeout',final_only=True)),
])
@pytest.mark.parametrize('backend_name', ['codex', 'protocol'])
def test_bare_a_modes_retain_their_distinct_scope_and_frozen_custom_literal(scope, flags, backend_name):
    literal='Preserve this exact custom scientific assessment literal.'
    job=dict(role='A',handoff_protocol=c.HANDOFF_PROTOCOL,native_role_instruction=literal,**flags)
    contract=guidance.role_contract(job)
    job['role_purpose_instruction']=contract
    task=c.response_instructions(job)
    if scope=='formal_review':
        task['review_instruction']='Independently assess the exact retained subject.'
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert guidance.purpose(job)==scope
    assert not guidance.advisory_assessment(job)  # Bare rendering is not a prepared ordinary-A contract.
    if scope!='protected_closeout':
        assert guidance.ASSESSMENT_SCOPE in contract
        for text in ('file identity', 'interface checks', 'mechanical checks', 'exact originals', 'stated limitations',
                'hidden score', 'unique generating model', 'less than perfect certainty'):
            assert text in contract
    if scope=='worker_consultation':
        assert 'a judgment W can use' in contract and 'then return to W' in contract
        assert 'candidate choice' in contract and 'deliver/finish/continue_w' not in contract
    elif scope=='formal_review':
        assert 'exact independent subject' in task['role_contract']
        assert contract not in instruction
        assert 'Do not edit the subject' in prompt
    elif scope=='protected_closeout':
        assert 'no new work is possible' in contract and 'Choosing deliver for one exact candidate authorises that delivery' in contract
    elif scope=='closeout':
        assert 'No new exploration is possible' in contract
    else:
        assert 'return continue_w with decision_request null' in contract
        assert 'W chooses the methods' in contract
    if scope!='formal_review':
        assert instruction.startswith(literal+'\n')
        assert prompt.count(literal)==1


def test_worker_owns_mechanism_handoff_and_invokes_h_a_only_when_useful():
    job=dict(role='W',handoff_protocol=c.HANDOFF_PROTOCOL,
        worker_fragment_policy=dict(context='same_session'))
    task=c.response_instructions(job)
    assert 'you own this research: its direction, methods and conclusions' in guidance.DEFAULT['W']
    assert 'judge them against the evidence and decide' in guidance.DEFAULT['W']
    assert 'you may ask E instead' in task['role_contract']
    assert 'revise_h: ask H for alternatives.' in task['stage_response']
    assert 'review: ask A to critique your reasoning.' in task['stage_response']
    assert 'decision: hand over to the final A before delivery.' in task['stage_response']
    assert 'The reply comes back to you as advice and grants nothing.' in task['stage_response']
    assert 'decision=formal A' not in json.dumps(task)
    assert "W asked you a specific question" in guidance.DEFAULT['H']


def test_prepared_h_consultation_freezes_wait_schema_and_rejects_dispatch_action(tmp_path):
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    root=prepare(tmp_path)
    finish(root,1,'W',[],stage_intent='revise_h')
    job=c.build_job(root,2,'H',[1],instruction='Suggest a discriminator for the retained question.',
        evidence_return=dict(role='W',step=1))
    assert job['worker_consultation_action']=='wait'
    schema=c.result_schema('H',**c.response_options(job))
    assert schema['properties']['next_action']['enum']==['wait']
    assert c.read(c.host_record(c.workspace(root,2))/'science-result.schema.json')==schema
    original=(root/'jobs/002.json').read_bytes()
    assert c.build_job(root,2,'H',[1],instruction=job['instruction'],evidence_return=job['evidence_return'])==job
    assert (root/'jobs/002.json').read_bytes()==original
    output=tmp_path/'consultation.json'
    payload=dict(summary='Bounded advice',scientific_result='A proposed discriminator, not an experiment.',
        limitations=['No new evidence'],next_action='experiment',route_reason='Advice only')
    c.write(output,payload);authored=output.read_bytes()
    with pytest.raises(OutputRepairRequired,match='expected one of wait'):
        c.science_payload(output,'H',**c.response_options(job))
    assert output.read_bytes()==authored
    payload['next_action']='wait';c.write(output,payload)
    assert c.science_payload(output,'H',**c.response_options(job))==payload


def test_legacy_h_consultation_without_new_marker_keeps_its_wider_output_contract(tmp_path):
    job=dict(role='H',purpose='worker_consultation')
    options=c.response_options(job)
    assert c.result_schema('H',**options)['properties']['next_action']['enum']==list(c.ACTIONS['H'])
    output=tmp_path/'old-consultation.json'
    payload=dict(summary='Retained old output',scientific_result='Original advice.',limitations=[],
        next_action='experiment',route_reason='Old authored field; consultation still returns to W.')
    c.write(output,payload);original=output.read_bytes()
    assert c.science_payload(output,'H',**options)==payload
    assert output.read_bytes()==original and 'worker_consultation_action' not in job


def test_prepared_worker_task_explains_the_exact_namespace_and_atomic_selection(tmp_path):
    root=prepare(tmp_path)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    assert 'w001.m1' in task['mechanism_identity'] and 'w001.control_test' in task['mechanism_identity']
    assert 'ASCII letter' in task['mechanism_identity']
    assert 'any unresolved ID refuses the whole selection' in task['stage_response']
    assert 'lineage.implementation_options' in task['stage_response']
    assert 'worker_consultation_action' not in job


@pytest.mark.parametrize('policy', [{}, dict(decision_contract_version=None), dict(decision_contract_version=1)])
def test_bare_a_exposes_required_decision_request_without_prepared_advisory_scope(policy):
    job=dict(role='A')
    fields=c.response_fields(job,policy)
    assert fields==['decision_request']
    job['scientific_response_fields']=fields
    request=dict(decision='mechanism',question='Which explanation survives the counterexample?',
        change_criterion='A matched control distinguishes the two retained explanations.')
    assert c.scientific_field(job,dict(decision_request=request),'decision_request')==request


@pytest.mark.parametrize('flags', [dict(purpose='worker_consultation'), dict(formal_review=True),
    dict(purpose='closeout'), dict(final_only=True), dict(final_report=True)])
def test_nonordinary_a_does_not_gain_a_further_work_request_field(flags):
    assert 'decision_request' not in c.response_fields(dict(role='A',**flags),{})


@pytest.mark.parametrize('previous', [None, 'An obsolete assessment instruction.'])
def test_formal_renderer_supplies_only_a_missing_or_changed_purpose_contract(previous):
    job=dict(role='A',handoff_protocol=c.HANDOFF_PROTOCOL,formal_review=True)
    contract=guidance.role_contract(job)
    task=dict(review_instruction='Independently assess the exact retained subject.')
    if previous is not None:task['role_contract']=previous
    _,instruction,_=native.render_scientific_request(job,task,{},backend_name='codex',
        instruction_transport='developer')
    assert instruction.count(contract)==1
    assert 'exact independent subject' in instruction
