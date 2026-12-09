"""Scientific advice is retained; actions resolve exact registered objects."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import accepted_budget, candidate_refs, contracts as c, continuation, native, originals
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_history_handoff import finish, scene, source, selection_explanation
from test_portfolio_contract import raw_author


def response(candidate=None, implementations=None):
    return dict(summary='Bounded comparison',scientific_result='Existing observations remain limited.',limitations=[],
        implementation_selection=implementations,next_action='continue_w',route_reason='Continue within the declared scope',
        candidate_recommendation=candidate,selection_explanation=selection_explanation() if candidate is not None else None,
        search_review=None,progress_assessment=None,decision_request=None,portfolio_review=None)


@pytest.mark.parametrize('text,missing',[
    ('1. The retained x_{max} observation and Python {"candidate": value} need comparison.',True),
    ('"The retained x_{max} observation needs comparison." I will continue.',True),
    ('[1, 2]',False),('null',False),('{"summary":',False),
    ('```json\n{"summary":\n```',False),
    ('The report follows.\n```json\n{"summary":\n```',False),
    ('The report follows.\n{"summary": "retained"}',False),
])
def test_reportless_prose_is_distinct_from_json_report_repair(text,missing):
    with pytest.raises(json.JSONDecodeError) as caught:
        c.decode_scientific_output(text)
    assert isinstance(caught.value,c.MissingScientificReportError) is missing


@pytest.mark.parametrize('recommendation', [None, 'W002-C001', 'W002-I004', 'W002-C999', 'local-'+'a'*64])
def test_candidate_schema_leaves_membership_to_the_consuming_action(tmp_path, recommendation):
    schema = c.result_schema('A', advisory_assessment=True)
    assert schema['additionalProperties'] is True
    assert set(schema['properties']) == {'summary', 'scientific_result', 'limitations', 'next_action', 'route_reason'}
    payload = response(recommendation, ['W002-I004'])
    payload['extra_science'] = dict(candidate_ids=[recommendation], subject={'id': 'an authored observation'})
    raw = tmp_path/'response.json'
    c.write(raw, payload)
    original = raw.read_bytes()
    assert c.science_payload(raw, 'A', advisory_assessment=True) == payload
    assert raw.read_bytes() == original


def test_scientific_explanation_length_is_not_output_admission(tmp_path):
    raw=tmp_path/'response.json';payload=response()
    payload.update(summary='',scientific_result='A detailed result. '*2000,route_reason='',
        portfolio_review='Scientific opportunity cost. '*2000,
        decision_request=dict(decision='candidate',question='Question '*2000,change_criterion='Evidence '*2000))
    c.write(raw,payload)
    assert c.science_payload(raw,'A')==payload


@pytest.mark.parametrize('recommendation',['W002-C999',{'observations':['limited']}],ids=['unavailable-string','unstructured-advice'])
def test_task_schema_and_consumption_omit_unused_auxiliary_fields_but_preserve_raw_science(scene,recommendation):
    source(scene)
    job,_,record=raw_author(scene,parents=(2,));work=c.workspace(scene,3)
    schema=c.read(record/'science-result.schema.json')
    assert job['scientific_response_fields']==['decision_request']
    assert schema==c.result_schema('A',**c.response_options(job))
    instructions=c.response_instructions(job);task=c.read(work/'science-task.json')
    assert set(instructions)=={'role_contract','implementation_reuse'}
    assert {key:task[key] for key in instructions}==instructions
    assert not {'final_response','delivery_selection'} & set(task)
    assert schema['required']==list(schema['properties'])
    assert not {'search_review','progress_assessment','decision_request','portfolio_review','candidate_comparison'} & set(schema['properties'])
    payload=response(recommendation,['W002-I001'])
    payload.update(search_review=['an ordinary scientific note'],progress_assessment='Scientific uncertainty',
        portfolio_review={'observations':['limited']},
        candidate_comparison={'unstructured':'comparison'},extra_science=['Original data'],
        candidate_ids=[{'note':'scientific data'}],scientific_annotation={'id':'a scientific object','subject':{'candidate_ids':[{}]}})
    c.write(record/'science-output.json',payload)
    original=(record/'science-output.json').read_bytes()
    outcome=c.read(record/'native-outcome.json')
    c.write(record/'native-outcome.json',dict(outcome,raw_ref=c.file_ref(record/'science-output.json')))
    inventory=c.accept_current_inventory(scene,3)
    assert inventory.selected_inputs==[]  # Ordinary advice cannot select W's implementation.
    c.seal_result_from_inventory(scene,3,inventory=inventory)
    result=c.validate(work)
    assert all(result[key]==value for key,value in payload.items())
    seal=c.read(record/'result-identity.json')
    assert not seal.get('selected_inputs')
    subject=recommendation if isinstance(recommendation,str) else 'candidate_recommendation'
    assert dict(code='candidate_recommendation_unresolved',subject=subject) in seal['control_outcome']['diagnostics']
    assert (record/'science-output.json').read_bytes()==original
    successor=c.build_job(scene,4,'H',[3])
    next_work=c.workspace(scene,4);ref=successor['direct_refs'][0]
    public_path=originals.resolve_root_ref(scene,dict(ref,path=str(next_work/ref['path'])))
    assert public_path==record/'science-output.json'
    public=c.read(public_path)
    assert public['candidate_ids']==payload['candidate_ids']
    assert public['scientific_annotation']==payload['scientific_annotation']
    assert public['candidate_recommendation']==payload['candidate_recommendation']
    assert (record/'science-output.json').read_bytes()==original
    with pytest.raises(continuation.ResumeUnavailable,match='worker_resume_unsupported'):
        continuation.validate_launcher(scene)


def test_scientific_extra_identity_words_are_not_framework_reference_slots():
    original='local-'+'a'*64;mapping={original:'W002-C001'}
    extra=dict(id=original,subject=original,candidate_ids=[{'note':'original science'},original])
    payload=dict(candidate_recommendation=original,unstructured=extra,
        implementation_selection=[original,dict(candidate_id=original)],
        candidate_comparison=dict(rows=[dict(candidate_id=original,explanation=extra)],candidate_id=original))
    public=candidate_refs.public_science_fields(payload,mapping)
    assert public['candidate_recommendation']=='W002-C001'
    assert public['implementation_selection']==['W002-C001',dict(candidate_id=original)]
    assert public['candidate_comparison']==dict(rows=[dict(candidate_id='W002-C001',explanation=extra)],candidate_id=original)
    assert public['unstructured']==extra and payload['candidate_recommendation']==original


def inherited_candidate_facts(tmp_path, payload, *, role='W', step=3, members=(1,2), cutoff=2):
    from scidiscovery.research_loop import accepted_prefix

    parent=tmp_path/'parent';child=tmp_path/'child'
    identity=dict(goal_id='original',settings_ref=dict(path=str(parent/'settings.json')))
    snapshot=originals._snapshot(dict(entries=[],origins={},prefix_entries=[
        dict(origin_identity=identity,step=number) for number in members]))
    owner=originals.NodeSource(identity,step,str(parent),child/originals.FORK_DIRECTORY,snapshot=snapshot)
    prefix=accepted_prefix.empty(parent,dict(goal_id='original'))
    prefix.update(count=len(members),cutoff=cutoff)
    job=dict(role=role,step=step,worker_view_version=1,direct_refs=[],history=dict(prefix=prefix))
    saved=c.result_projection(job,payload)
    data=c._projection_bytes(saved)
    seal=dict(candidate_reference_version=2,result_sha256=hashlib.sha256(data).hexdigest(),
        raw_sha256=hashlib.sha256(b'').hexdigest(),result_ref=dict(path='result.json',size_bytes=len(data)),
        raw_ref=dict(path='science-output.json',size_bytes=0,file_stat=[0,0,0,0]))
    return child,dict(owner=owner,job=job,payload=payload,observation=dict(candidates=[]),
        raw_binding_sha256=seal['raw_sha256'],result=saved,seal=seal,seal_ref=dict(path='result-identity.json'))


@pytest.mark.parametrize('slot',['implementation_selection','candidate_comparison'])
def test_inherited_custom_candidate_projects_when_only_selection_or_comparison_mentions_it(tmp_path,slot):
    from scidiscovery.research_loop import accepted_search, handoff_state

    raw='custom-model'
    payload=response()
    payload[slot]=([raw,'W001-I001'] if slot=='implementation_selection' else
        dict(rows=[dict(candidate_id=raw,note=dict(candidate_id=raw))],candidate_id=raw))
    payload['extra_science']=dict(candidate_id=raw,candidate_ids=[raw])
    root,facts=inherited_candidate_facts(tmp_path,payload)
    canonical=candidate_refs.origin_candidate(facts['owner'].origin_identity,raw)
    row=dict(first_step=1,origin_identity=facts['owner'].origin_identity,observation=dict(id=canonical))
    requested=[]
    def lookup(key):
        requested.append(key)
        return row if key==accepted_search.key('candidate',canonical) else None
    before=copy.deepcopy(payload)
    control=handoff_state.source_facts_from_sealed(root,facts,head=SimpleNamespace(row=lookup))['control'][1]
    if slot=='implementation_selection':
        assert control[slot]==[canonical,'W001-I001']
    else:
        assert control[slot]==dict(rows=[dict(candidate_id=canonical,note=dict(candidate_id=raw))],candidate_id=raw)
    assert control['extra_science']==payload['extra_science'] and payload==before
    assert accepted_search.key('candidate',canonical) in requested


@pytest.mark.parametrize('role,slot,raw',[
    ('W','candidate_nominations','later-model'),('A','candidate_recommendation','run-1'),
    ('A','implementation_selection','later-model'),('A','candidate_comparison','later-model')])
def test_inherited_choice_cannot_promote_a_candidate_first_observed_after_its_cut(tmp_path,role,slot,raw):
    from scidiscovery.research_loop import handoff_state

    payload=response()
    payload[slot]=({'extras':[dict(candidate=raw,reason='Unconfirmed model')]} if slot=='candidate_nominations'
        else raw if slot=='candidate_recommendation' else [raw] if slot=='implementation_selection'
        else dict(rows=[dict(candidate_id=raw)]))
    root,facts=inherited_candidate_facts(tmp_path,payload,role=role,step=1,members=(),cutoff=0)
    canonical=candidate_refs.origin_candidate(facts['owner'].origin_identity,raw)
    row=dict(first_step=2,origin_identity=facts['owner'].origin_identity,observation=dict(id=canonical))
    control=handoff_state.source_facts_from_sealed(root,facts,head=SimpleNamespace(row=lambda _:row))['control'][1]
    assert control[slot]==payload[slot]


@pytest.mark.parametrize('members,cutoff,first_step,expected_bound',[
    ((1,2),2,1,True),((2,),2,1,False),((1,),1,2,False)])
def test_inherited_candidate_requires_membership_in_exact_sparse_cut(tmp_path,members,cutoff,first_step,expected_bound):
    from scidiscovery.research_loop import handoff_state

    raw='custom-model';payload=dict(candidate_comparison=dict(rows=[dict(candidate_id=raw)]))
    _,facts=inherited_candidate_facts(tmp_path,payload,members=members,cutoff=cutoff)
    canonical=candidate_refs.origin_candidate(facts['owner'].origin_identity,raw)
    row=dict(first_step=first_step,origin_identity=facts['owner'].origin_identity,observation=dict(id=canonical))
    mapping=handoff_state._source_input_mapping(facts,head=SimpleNamespace(row=lambda _:row))
    assert mapping=={raw:canonical if expected_bound else raw}


@pytest.mark.parametrize('change',[
    dict(origin_identity=dict(goal_id='other',settings_ref=dict(path='/other/settings.json'))),
    dict(observation=dict(id='wrong-original')),dict(first_step=0),dict(first_step='2')])
def test_future_candidate_rows_still_require_exact_original_provenance(tmp_path,change):
    raw='later-model'
    _,facts=inherited_candidate_facts(tmp_path,dict(candidate_recommendation=raw),step=1,members=(),cutoff=0)
    canonical=candidate_refs.origin_candidate(facts['owner'].origin_identity,raw)
    row=dict(first_step=2,origin_identity=facts['owner'].origin_identity,observation=dict(id=canonical))
    row.update(change)
    with pytest.raises(ValueError,match='exact frozen original'):
        candidate_refs.source_input_mapping_from_rows(facts['owner'],facts['job'],{raw:row})


@pytest.mark.parametrize('membership',['absent','retained','corrupt'])
def test_old_inherited_membership_uses_only_exact_transported_point_record(tmp_path,monkeypatch,membership):
    from scidiscovery.research_loop import accepted_prefix, handoff_state

    raw='custom-model';_,facts=inherited_candidate_facts(tmp_path,dict(candidate_recommendation=raw))
    prior=facts['owner'];prefix=facts['job']['history']['prefix'];entries=[]
    relative=f'{accepted_prefix.MEMBERS}/original/original/001.json'
    if membership!='absent':
        stored='inherited/original/'+relative
        c.write(prior.storage_root/stored,dict(branch=prefix['branch'],origin_identity=prior.origin_identity,
            step=1,ordinal=1 if membership=='retained' else 0))
        entries.append(dict(origin_identity=prior.origin_identity,path=relative,storage_path=stored))
    owner=originals.NodeSource(prior.origin_identity,prior.step,prior.original_root,prior.storage_root,tuple(entries))
    facts['owner']=owner
    canonical=candidate_refs.origin_candidate(owner.origin_identity,raw)
    row=dict(first_step=1,origin_identity=owner.origin_identity,observation=dict(id=canonical))
    if membership=='absent':
        monkeypatch.setattr(originals,'resolve_ref',lambda *args,**kwargs:
            pytest.fail('Missing transported membership followed the live original'))
    with handoff_state.loading():
        if membership=='corrupt':
            with pytest.raises(ValueError,match='exact frozen membership'):
                handoff_state._source_input_mapping(facts,head=SimpleNamespace(row=lambda _:row))
        else:
            assert handoff_state._source_input_mapping(facts,head=SimpleNamespace(row=lambda _:row))=={
                raw:canonical if membership=='retained' else raw}


def test_empty_inherited_candidate_slots_do_not_reopen_legacy_history(tmp_path,monkeypatch):
    from scidiscovery.research_loop import handoff_state

    _,facts=inherited_candidate_facts(tmp_path,dict(scientific_result='Only ordinary scientific text.'))
    facts['job']['history'].pop('prefix')
    monkeypatch.setattr(candidate_refs,'source_input_mapping',lambda *args,**kwargs:
        pytest.fail('No addressed candidate inputs require a historical lookup'))
    assert handoff_state._source_input_mapping(facts,head=None)=={}


def test_source_input_ids_collects_only_typed_candidate_slots():
    observation=dict(current_candidate=dict(candidate_id='current'),actual_submission=dict(candidate_id='submission'),
        contexts=[dict(candidate_id='context',parent=dict(candidate_id='parent',source='prior_node')),
            dict(candidate_id='own-context',parent=dict(candidate_id='own-parent',source='same_node_completed_call'))],
        candidates=[dict(id='own-context'),dict(id='own-candidate')])
    payload=dict(candidate_recommendation='recommended',
        candidate_nominations=dict(representatives=[dict(candidate='representative')],extras=[dict(candidate='extra')]),
        implementation_selection=['selected',dict(candidate_id='unstructured-selection')],
        candidate_comparison=dict(rows=[dict(candidate_id='compared',note=dict(candidate_id='unstructured-note')),
            dict(candidate_id='own-candidate'),'unstructured-row'],candidate_id='unstructured-table'),
        extra_science=dict(candidate_id='unstructured-science',candidate_ids=['unstructured-list']))
    assert candidate_refs.source_input_ids(observation,payload)=={
        'current','submission','context','parent','recommended','representative','extra','selected','compared'}


@pytest.mark.parametrize('invalid',['object','overflow'])
def test_invalid_explicit_implementation_selection_cannot_inherit_a_previous_choice(scene,invalid):
    source(scene)
    _,_,previous=finish(scene,3,'W',[2],stage_intent='handoff',selection=['W002-I001'])
    previous_raw=(previous/'science-output.json').read_bytes()
    job=c.build_job(scene,4,'W',[3]);work=c.workspace(scene,4);record=c.host_record(work)
    assert [row['label'] for row in job['selected_inputs']]==['W002-I001']
    payload=dict(summary='Partial conclusion',scientific_result='The explicit selection is unavailable.',limitations=[],
        implementation_selection={'invalid':'explicit choice'} if invalid=='object' else ['W002-I001','overflow-sentinel'],stage_intent='handoff')
    intent=dict(task_ref=c.record_ref(scene/'jobs/004.json'))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(scene,4,record,intent)
    original=json.dumps(payload).replace('"overflow-sentinel"','1e999').encode()
    (record/'science-output.json').write_bytes(original)
    c.write(record/'usage.json',dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,native_started=False,usage=native.usage(scene),
        raw_ref=c.file_ref(record/'science-output.json')))
    inventory=c.accept_current_inventory(scene,4)
    assert inventory.selected_inputs==[]
    assert [set(item) for item in inventory.selection_diagnostics]==[{'code','subject'}]
    assert [item['code'] for item in inventory.selection_diagnostics]==['implementation_unresolved']
    consumed=native.usage(scene)
    with pytest.raises(OutputRepairRequired,match='implementation_selection'):
        c.seal_result_from_inventory(scene,4,inventory=inventory)
    assert not (record/'result-identity.json').exists() and not (record/'result.json').exists()
    assert not (work/'conclusion.json').exists() and not (scene/'jobs/005.json').exists()
    assert (record/'science-output.json').read_bytes()==original
    assert (previous/'science-output.json').read_bytes()==previous_raw
    assert native.usage(scene)==consumed


@pytest.mark.parametrize('field',['extra_science','candidate_recommendation','surrogate_key'])
def test_unrepresentable_optional_field_keeps_exact_raw_and_bound_parent_original(scene,field):
    source(scene)
    _,_,record=raw_author(scene,parents=(2,));work=c.workspace(scene,3)
    payload=response()
    key='\ud800' if field=='surrogate_key' else field
    payload[key]='an ordinary note' if field=='surrogate_key' else ['overflow-sentinel']
    original=json.dumps(payload).replace('"overflow-sentinel"','1e999').encode()
    (record/'science-output.json').write_bytes(original)
    outcome=c.read(record/'native-outcome.json')
    c.write(record/'native-outcome.json',dict(outcome,raw_ref=c.file_ref(record/'science-output.json')))
    c.seal_result(scene,3);result=c.validate(work)
    assert result['summary']==payload['summary'] and key not in result
    if field=='candidate_recommendation':
        diagnostics=c.read(record/'result-identity.json')['control_outcome']['diagnostics']
        assert dict(code='candidate_recommendation_unresolved',subject='candidate_recommendation') in diagnostics
    note=next(value for value in result.values() if isinstance(value,dict) and value.get('kind')=='scientific_projection')
    assert note['diagnostics'][0]['code']=='unrepresentable_scientific_field'
    assert (record/'science-output.json').read_bytes()==original
    successor=c.build_job(scene,4,'H',[3]);next_work=c.workspace(scene,4)
    public=c.read(next_work/successor['direct_refs'][0]['path'])
    note=next(value for value in public.values() if isinstance(value,dict) and value.get('kind')=='scientific_projection')
    bound_original=originals.resolve_root_ref(scene,dict(path=str(next_work/note['original'])))
    assert bound_original==record/'science-output.json'
    assert bound_original.read_bytes()==original
    assert 'Infinity' not in (record/'result.json').read_text()
    c._validate_inputs(scene,next_work,successor)
    bound_original.chmod(0o600);bound_original.write_bytes(original+b' ')
    with pytest.raises(ValueError,match='changed'):
        c._validate_inputs(scene,next_work,successor)


def test_legacy_envelope_preserves_types_of_authored_json():
    job = dict(role='W', step=1, history={}, direct_refs=[])
    authored = dict(candidate_nominations=dict(representatives=[], gaps=[], extras=[
        dict(candidate=None, reason='Fixture', annotations=[True, 1])]))
    saved = c.result_projection(job, authored)
    seal = dict(result_ref=dict(size_bytes=len(c._projection_bytes(saved))))
    assert c._sealed_control(job, authored, seal, saved) == authored

    altered = copy.deepcopy(saved)
    altered['candidate_nominations']['extras'][0]['annotations'].reverse()
    assert saved == altered and c._projection_bytes(saved) != c._projection_bytes(altered)
    with pytest.raises(ValueError, match='differs from author science'):
        c._sealed_control(job, authored, seal, altered)
