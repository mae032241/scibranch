"""Inherited W nominations resolve against their exact frozen candidate pool."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import (
    candidate_nominations, candidate_refs, contracts as c, experiments,
    generic_results, history, originals,
)


def declaration(candidate):
    return dict(representatives=[dict(mechanism_ref='h001.m1',candidate=candidate,reason='Retained original')],
        extras=[],gaps=[])


def unresolved(authored):
    value=copy.deepcopy(authored)
    for row in value['representatives']:row['candidate']=None
    return value


def frozen_source(tmp_path,monkeypatch,*,receipt_step=2,raw_step=2,status='known_success',retained=True):
    child=tmp_path/'child';parent=tmp_path/'unavailable-parent'
    storage=child/'host-runtime/fork'
    identity=dict(goal_id='origin',settings_ref=dict(path=str(parent/'settings.json')))
    job=dict(role='W',step=2,worker_view_version=1,experiment_mode='local',
        history=dict(candidate_ids=[],nodes=[]))
    call=dict(call_id='original-call',scope=dict(step=2),status='known_success',
        result_protocol=experiments.LOCAL_RESULT_PROTOCOL,completed=dict(path='completed.json'),
        outputs=[dict(name='candidate.json',path='candidate.json')],
        execution=dict(result=dict(status='available',
            candidates=[dict(artifact='artifacts/candidate.json',metric='loss')],
            outputs=[dict(path='artifacts/candidate.json')],metrics=[dict(name='loss',value=1.)])))
    candidates=generic_results.candidates([call]) if retained else []
    call['status']=status
    raw=dict(path=str(parent/f'native-evidence/{raw_step:03d}/continuations/001/science-output.json'),size_bytes=10)
    observation=dict(binding=history._observer_binding(raw,dict(adapter_ref='registered-originals-v1')),
        candidates=candidates,managed_calls=[call],current_candidate=None,actual_submission=None,contexts=[])
    seal=dict(raw_ref=dict(path=str(parent/'native-evidence/002/continuations/001/science-output.json'),size_bytes=10),
        observations=dict(path=f'host-history/observations/{receipt_step:03d}.json'))
    values={'settings.json':dict(goal_id='origin'),'jobs/002.json':job,
        'native-evidence/002/result-identity.json':seal,
        f'host-history/observations/{receipt_step:03d}.json':observation}
    entries=[]
    for relative,value in values.items():
        stored=f'inherited/origin/{relative}'
        c.write(storage/stored,value)
        entries.append(dict(origin_identity=identity,path=relative,storage_path=stored,
            size_bytes=(storage/stored).stat().st_size,visibility='host_proof'))
    source=originals.NodeSource(identity,2,str(parent),storage,tuple(entries))
    validated=[]
    def validate_managed(owner,task,rows,*,controls_only=False):
        assert owner is source and task==job and rows==[call] and controls_only is True
        validated.append(owner)
    monkeypatch.setattr(history,'validate_managed_original',validate_managed)
    def live_calls(*_args,**_kwargs):
        pytest.fail('Inherited nomination tried to recapture live managed records')
    monkeypatch.setattr(history,'managed_calls',live_calls)
    return child,source,job,call,validated


def test_inherited_nomination_reads_exact_frozen_source_without_child_or_parent_jobs(tmp_path,monkeypatch):
    child,source,job,call,validated=frozen_source(tmp_path,monkeypatch)
    chosen=dict(call_id=call['call_id'],artifact='artifacts/candidate.json')
    payload=dict(candidate_nominations=declaration(chosen))
    before=copy.deepcopy(payload)
    value=candidate_refs.control_payload(job,payload,root=child,source=source)
    assert value['candidate_nominations']['representatives'][0]['candidate']=='local-002-original-call-001'
    # The observation owner validates managed originals; this consumer does not repeat it.
    assert payload==before and validated==[]
    assert not (child/'jobs/002.json').exists()
    assert not (tmp_path/'unavailable-parent').exists()


@pytest.mark.parametrize('choice',[
    dict(call_id='other-call',artifact='artifacts/candidate.json'),
    dict(call_id='original-call',artifact='artifacts/other.json'),
])
def test_inherited_nomination_never_guesses_unresolved_exact_candidate_choice(tmp_path,monkeypatch,choice):
    child,source,job,_,_=frozen_source(tmp_path,monkeypatch)
    authored=declaration(choice)
    before=copy.deepcopy(authored)
    # Unresolvable advice keeps its mechanism and reason but names no candidate.
    assert candidate_nominations.resolve(child,job,authored,source=source)==unresolved(authored)
    assert authored==before


@pytest.mark.parametrize('status,retained',[('unknown',True),('known_success',False)])
def test_inherited_nomination_cannot_upgrade_unknown_or_unretained_declaration(tmp_path,monkeypatch,status,retained):
    child,source,job,_,_=frozen_source(tmp_path,monkeypatch,status=status,retained=retained)
    authored=declaration(dict(call_id='original-call',artifact='artifacts/candidate.json'))
    assert candidate_nominations.resolve(child,job,authored,source=source)==unresolved(authored)


@pytest.mark.parametrize('options,message',[
    (dict(receipt_step=3),'lost its exact producer'),
    (dict(raw_step=3),'binding changed'),
])
def test_inherited_observation_owner_keeps_original_binding_checks(tmp_path,monkeypatch,options,message):
    _,source,job,_,_=frozen_source(tmp_path,monkeypatch,**options)
    seal=c.read(originals.source_record(source,'result-identity.json'))
    with pytest.raises(history.ObserverIntegrityError,match=message):
        history.validate_observation_original(source,job,seal,controls_only=True)


def test_inherited_nomination_rejects_different_source_task(tmp_path,monkeypatch):
    child,source,job,_,_=frozen_source(tmp_path,monkeypatch)
    authored=declaration(dict(call_id='original-call',artifact='artifacts/candidate.json'))
    with pytest.raises(ValueError,match='exact source task'):
        candidate_nominations.resolve(child,dict(job,step=3),authored,source=source)


def test_nomination_string_reference_receives_current_typed_source(tmp_path,monkeypatch):
    child,source,job,_,_=frozen_source(tmp_path,monkeypatch)
    source_facts=dict(job=job,owner=source,observation=None,candidate_rows={})
    resolved=[]
    def resolve(root,task,candidate,*,source=None,source_facts=None,version):
        resolved.append((root,task,candidate,source,source_facts,version))
        return 'exact-original-candidate'
    monkeypatch.setattr(candidate_refs,'resolve_reference',resolve)
    value=candidate_refs.control_payload(job,dict(candidate_nominations=declaration('H001-C001')),
        root=child,source=source,source_facts=source_facts)
    assert value['candidate_nominations']['representatives'][0]['candidate']=='exact-original-candidate'
    assert resolved==[(child,job,'H001-C001',source,source_facts,2)]
    assert resolved[0][4] is source_facts


@pytest.mark.parametrize('version',[1,2])
def test_legacy_recommendation_without_prefix_keeps_its_exact_authored_identifier(tmp_path,monkeypatch,version):
    from scidiscovery.research_loop import accepted_prefix

    job=dict(role='A',step=2,worker_view_version=1,history=dict(candidate_ids=[],nodes=[]))
    payload=dict(candidate_recommendation='W001-I001',scientific_result='A retained recommendation.')
    before=copy.deepcopy((job,payload))
    def unavailable(*args,**kwargs):
        pytest.fail('Legacy immutable science has no accepted-prefix descriptor')
    monkeypatch.setattr(accepted_prefix,'for_job',unavailable)
    monkeypatch.setattr(accepted_prefix,'current',unavailable)
    assert candidate_refs.control_payload(job,payload,root=tmp_path,version=version)==payload
    assert (job,payload)==before


def test_nested_frozen_cut_preserves_equal_custom_candidate_ids_from_two_origins(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget, accepted_prefix

    child=tmp_path/'child';storage=child/originals.FORK_DIRECTORY
    identities={name:dict(goal_id=name,settings_ref=dict(path=str(tmp_path/name/'settings.json')))
        for name in ('A','B')}
    prefix=accepted_prefix.empty(tmp_path/'B',dict(goal_id='B'))
    prefix.update(count=2,cutoff=2)
    base=accepted_prefix.MEMBERS+'/B'
    entries=[]
    def retain(origin,path,value):
        stored='inherited/'+origin+'/'+path
        c.write(storage/stored,value)
        entries.append(dict(origin_identity=identities[origin],path=path,storage_path=stored,
            size_bytes=(storage/stored).stat().st_size,visibility='host_proof'))
    for step,origin in enumerate(('A','B'),1):
        event_path=f'host-history/scientific-events/{step:03d}.json'
        row=dict(first_step=step,origin_identity=identities[origin],observation=dict(id='run-1'),
            public_reference=f'W{step:03d}-C001/artifacts/model.bin')
        retain(origin,event_path,dict(kind='scientific_seal',step=step,index_updates={
            'search/candidate/run-1':dict(current=row)}))
        member=dict(branch=identities['B'],origin_identity=identities[origin],step=step,ordinal=step,
            seal_ref=dict(path=f'native-evidence/{step:03d}/result-identity.json'),
            navigation=dict(path=f'nodes/{origin}/{step:03d}/index.json'),
            scientific_event=dict(path=event_path,origin_identity=identities[origin]))
        retain('B',f'{base}/ordinals/{step:09d}.json',dict(origin_identity=identities[origin],step=step))
        retain('B',f'{base}/{origin}/{step:03d}.json',member)
    prefix['tip']={key:member[key] for key in ('origin_identity','step','seal_ref','navigation')}
    snapshot=originals._snapshot(dict(entries=entries,origins={name:dict(identity=identity,
        original_root=str(tmp_path/name)) for name,identity in identities.items()}))
    source=originals.NodeSource(identities['B'],3,str(tmp_path/'B'),storage,snapshot=snapshot)
    job=dict(role='W',step=3,worker_view_version=1,history=dict(prefix=prefix))
    before=copy.deepcopy(job)
    monkeypatch.setattr(accepted_prefix,'current',lambda *args,**kwargs:
        pytest.fail('Nested immutable lookup reopened the live accepted prefix'))
    monkeypatch.setattr(accepted_budget,'search_row',lambda *args,**kwargs:
        pytest.fail('Nested immutable lookup read the live search ledger'))
    inherited_id=candidate_refs.origin_candidate(identities['A'],'run-1')
    rows=accepted_prefix.original_candidates(source,job,['run-1',inherited_id])
    assert set(rows)=={inherited_id,'run-1'}
    assert rows[inherited_id]['origin_identity']==identities['A']
    assert rows['run-1']['origin_identity']==identities['B']
    facts=dict(candidate_rows=rows)
    for reference,expected in (('W001-C001/artifacts/model.bin',inherited_id),
            ('W002-C001/artifacts/model.bin','run-1')):
        assert candidate_refs.resolve_reference(child,job,reference,source=source,source_facts=facts)==expected
    with pytest.raises(candidate_refs.UnresolvedCandidateReference,match='ambiguous'):
        candidate_refs.resolve_reference(child,job,'C001',source=source,source_facts=facts)
    assert job==before


def test_current_candidate_cannot_hide_multiple_historical_short_handle_matches(tmp_path,monkeypatch):
    _,_,_,call,_=frozen_source(tmp_path,monkeypatch)
    call=copy.deepcopy(call);call['scope']=dict(step=3)
    job=dict(role='W',step=3,worker_view_version=1,history=dict(prefix=dict(count=2,cutoff=2)))
    rows={f'candidate-{step}':dict(first_step=step,observation=dict(id=f'candidate-{step}'),
        public_reference=f'W{step:03d}-C001/artifacts/model.bin') for step in (1,2)}
    facts=dict(job=job,observation=dict(managed_calls=[call],candidates=generic_results.candidates([call])),
        candidate_rows=rows)
    authored=declaration('C001')
    assert candidate_nominations.resolve(tmp_path,job,authored,source_facts=facts)==unresolved(authored)


@pytest.mark.process_e2e
@pytest.mark.parametrize('generation',['current','unmarked'])
def test_real_fork_implementation_recommendation_unwraps_exact_custom_candidate(tmp_path,monkeypatch,generation):
    from scidiscovery.research_loop import (
        accepted_budget, accepted_prefix, controller, fork_service, handoff_state,
    )
    from test_history_handoff import finish

    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Assess the retained synthetic implementation.')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,['never-launched'],max_tokens=10000,max_seconds=3600,max_steps=8,
        model='fixture',reasoning_effort='high',search_policy=None,
        history_observer=dict(adapter=str(Path(__file__).resolve().parents[2]/
            'plugins/cov_execution/cov_execution/observer.py'),config=dict(runs='runs',evaluation_key='fixture-public')))
    (root/'runs').mkdir()
    (root/'runs/model.bin').write_bytes(b'Synthetic retained model; never executed.')
    script=c.workspace(root,1)/'artifacts/train.py'
    (root/'runs/results.jsonl').write_text(json.dumps(dict(run_id=1,ok=True,val_score=.6,val_acc=.6,
        model_path='/opt/exp/runs/model.bin',script=str(script)))+'\n')
    finish(root,1,'W',[],files={'train.py':'def train(train_df,val_df): return None\n'},stage_intent='handoff')
    prepare_node=accepted_prefix.prepare_node
    def historical_prepare(root,job,value,seal,**options):
        # Simulate first publication by the pre-marker producer. Existing
        # sealed originals are never rewritten to manufacture compatibility.
        seal.pop('candidate_reference_version',None)
        seal.pop('result_sha256',None)
        return prepare_node(root,job,value,seal,**options)
    with monkeypatch.context() as publication:
        if generation=='unmarked':
            publication.setattr(accepted_prefix,'prepare_node',historical_prepare)
        _,_,record=finish(root,2,'A',[1],recommendation='W001-I001')
    assert c.read(record/'result.json')['candidate_recommendation']=='run-1'
    c.build_job(root,3,'W',[1,2])
    child=tmp_path/'child'
    limits=dict(max_tokens=200,max_seconds=30,max_steps=2)
    plan=fork_service.preview(root,3,child,budget=limits)
    fork_service.create(root,3,child,budget=limits,expected_preview_id=plan['preview_id'],
        operation_id='inherited-implementation-recommendation')
    source=originals.node(child,2)
    assert source.inherited
    seal_path=originals.source_record(source,'result-identity.json')
    seal=c.read(seal_path)
    if generation=='current':
        assert seal['candidate_reference_version']==2 and isinstance(seal['result_sha256'],str)
    else:
        assert 'candidate_reference_version' not in seal and 'result_sha256' not in seal
    raw=originals.resolve_ref(source,seal['raw_ref'])
    result=originals.resolve_ref(source,seal['result_ref'])
    intent=c.read(originals.source_record(source,'native-intent.json'))
    saved={path:path.read_bytes() for path in (seal_path,raw,result)}
    assert c.read(raw)['candidate_recommendation']=='W001-I001'
    expected=candidate_refs.origin_candidate(source.origin_identity,'run-1')
    frozen=originals.source_job(source)
    head=accepted_budget.read(child)
    with monkeypatch.context() as immutable:
        immutable.setattr(accepted_prefix,'current',lambda *args,**kwargs:
            pytest.fail('Immutable validation reopened the live accepted prefix'))
        with monkeypatch.context() as immutable_lookup:
            immutable_lookup.setattr(accepted_budget,'search_row',lambda *args,**kwargs:
                pytest.fail('Immutable candidate validation read the live search ledger'))
            payload,envelope=c._sealed_science(frozen,seal,raw,result,intent=intent,source=source)
            assert payload['candidate_recommendation']==envelope['candidate_recommendation']=='run-1'
        assert c.validate_original(source)['candidate_recommendation']=='run-1'
    with handoff_state.scope(child):
        facts=handoff_state.source_facts(child,2,head=head)
        assert facts['control'][1]['candidate_recommendation']==expected
    assert all(path.read_bytes()==value for path,value in saved.items())


@pytest.mark.parametrize('sealed',[False,True])
def test_local_nomination_preserves_sealed_receipt_and_live_call_paths(tmp_path,monkeypatch,sealed):
    root,_,job,call,_=frozen_source(tmp_path,monkeypatch)
    record=root/'native-evidence/002'
    monkeypatch.setattr(c,'host_record',lambda _work:record)
    inventory=None
    authored=declaration(dict(call_id='original-call',artifact='artifacts/candidate.json'))
    if sealed:
        c.write(record/'result-identity.json',dict(observations=dict(path='host-history/observations/002.json')))
        c.write(root/'host-history/observations/002.json',dict(managed_calls=[call]))
    else:
        # An unsealed node consumes only its owner-accepted inventory; never live records.
        with pytest.raises(ValueError,match='accepted inventory'):
            candidate_nominations.resolve(root,job,authored)
        inventory=SimpleNamespace(managed_calls=[call])
    result=candidate_nominations.resolve(root,job,authored,inventory=inventory)
    assert result['representatives'][0]['candidate']=='local-002-original-call-001'
