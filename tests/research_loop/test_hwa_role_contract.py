"""Purpose-specific H/W/A requests; inert fixtures grant no scientific verdict."""
import pytest

from scidiscovery.research_loop import contracts as c, guidance, native, protocol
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
    assert job['handoff_protocol']==protocol.CURRENT
    assert 'research_strategy_version' not in job and 'advisory_scope_version' not in job
    assert guidance.advisory_assessment(job)
    assert 'delivery_selection' not in task
    assert c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']==['continue_w']
    assert not {'search_review','portfolio_review','final_coverage'} & set(job['scientific_response_fields'])
    assert not {'breadth_response','portfolio_response','final_coverage_response','portfolio_assessment'} & set(task)
    prompt,_,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt')
    assert prompt.count(contract)==1  # The first turn inlines the frozen task.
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
    advisory=scope in {'assessment','worker_consultation'}
    assert guidance.advisory_assessment(job) is advisory
    if advisory:
        assert 'This is advice to W during the research, not a decision.' in contract
        assert guidance.ASSESSMENT_SCOPE not in contract
    elif scope!='protected_closeout':
        assert guidance.ASSESSMENT_SCOPE in contract
    if scope=='formal_review':
        assert contract not in instruction
    else:
        assert instruction.startswith(literal+'\n')
        assert prompt.count(literal)==1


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


def test_prepared_worker_task_keeps_namespace_and_selection_interface(tmp_path):
    root=prepare(tmp_path)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    assert 'w001.m1' in task['mechanism_identity'] and 'w001.control_test' in task['mechanism_identity']
    assert 'implementation_navigation' not in task
    assert 'ID preview: . More:' not in str(task)
    assert c.IMPLEMENTATION_REUSE in task['stage_response']
    assert 'worker_consultation_action' not in job


@pytest.mark.parametrize('view,has_preview,has_more', [
    ({}, False, False),
    (dict(node_count=2,indexes=dict(nodes='inputs/history/nodes/g001/002/index.json')), False, False),
    (dict(implementation_options=[dict(id='W001-I001')]), True, False),
    (dict(implementation_options=[dict(id=''),dict(id=None),{}]), False, False),
    (dict(implementation_options_omitted_count=3), False, False),
    (dict(implementation_options_omitted_count=3,indexes=dict(nodes='/host/private/index.json')), False, False),
    (dict(implementation_options_omitted_count=3,indexes=dict(nodes='inputs/history/../private.json')), False, False),
    (dict(implementation_options_omitted_count=3,indexes=dict(nodes='inputs/history/nodes/g001/002/index.json')),
        False, True),
    (dict(implementation_options=[dict(id='W001-I001')],implementation_options_omitted_count=1,
        indexes=dict(nodes='inputs/history/pages/0001.json')), True, True),
    (dict(implementation_options_omitted_count=3,indexes=dict(nodes='inputs/lineage/nodes/0001.json')),
        False, True),
])
def test_implementation_navigation_uses_only_public_ids_and_known_omissions(view, has_preview, has_more):
    job=dict(role='W',history=dict(view=view,candidate_ids=['private-candidate']),
        implementation_options=[dict(id='host-only-implementation')])
    navigation=c.implementation_navigation(job)
    assert ('ID preview:' in navigation)==has_preview
    assert ('W001-I001' in navigation)==has_preview
    assert ('More:' in navigation)==has_more
    if has_more:
        index=view['indexes']['nodes']
        assert index not in navigation and 'lineage.indexes.nodes in science-task.json' in navigation
        node_index=index.startswith('inputs/history/nodes/')
        for field in ('implementations_next_page','next_page','previous'):
            assert (field in navigation)==node_index
        if node_index:
            assert 'Read implementations' in navigation
            assert 'beside that index' in navigation
            assert 'previous under inputs/history/' in navigation
    assert 'index/next_page' not in navigation
    instructions=c.response_instructions(job)
    if has_preview or has_more:
        assert instructions['implementation_navigation']==navigation
    else:
        assert 'implementation_navigation' not in instructions
        assert c.implementation_guidance(job)==c.IMPLEMENTATION_REUSE
    assert 'host-only-implementation' not in str(instructions)
    assert 'private-candidate' not in str(instructions)


def test_implementation_navigation_bounds_public_preview_without_inventing_an_index():
    job=dict(history=dict(view=dict(implementation_options=[dict(id=f'W001-I{number:03d}')
        for number in range(1,6)])))
    navigation=c.implementation_navigation(job)
    for number in range(1,5):assert f'W001-I{number:03d}' in navigation
    assert 'W001-I005' not in navigation
    assert 'More: lineage.implementation_options' in navigation
    assert 'lineage.indexes' not in navigation


def test_frozen_worker_navigation_remains_readable_and_rejects_changes(tmp_path):
    from scidiscovery.research_loop import accepted_budget

    root=prepare(tmp_path)
    finish(root,1,'W',[],files={'candidate.txt':'Retained implementation.'},stage_intent='handoff')
    job=c.build_job(root,2,'W',[1])
    work=c.workspace(root,2)
    path=work/'science-task.json'
    task=c.read(path)
    assert task['implementation_navigation']==c.implementation_navigation(job)
    original=path.read_bytes()
    base=c.settings(root)
    head=accepted_budget.read(root)
    policy=c.settings_for_job(root,job,base=base,head=head)
    facts=c.load_validated_input_facts(root,work,job,base=base,policy=policy,head=head)
    assert facts['task_view']==task
    assert path.read_bytes()==original

    task['implementation_navigation']+=' Changed navigation.'
    c.write(path,task)
    with pytest.raises(ValueError,match='Accepted scientific task seal changed'):
        c.load_validated_input_facts(root,work,job,base=base,policy=policy,head=head)
    path.write_bytes(original)
    assert path.read_bytes()==original


@pytest.mark.parametrize('policy', [{}, dict(decision_contract_version=None), dict(decision_contract_version=1)])
def test_bare_a_exposes_required_decision_request_without_prepared_advisory_scope(policy):
    job=dict(role='A')
    fields=c.response_fields(job,policy)
    assert fields==['decision_request']
    job['scientific_response_fields']=fields
    request=dict(decision='mechanism',question='Which explanation survives the counterexample?',
        change_criterion='A matched control distinguishes the two retained explanations.')
    assert c.scientific_field(job,dict(decision_request=request),'decision_request')==request


@pytest.mark.parametrize('flags', [dict(formal_review=True),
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
