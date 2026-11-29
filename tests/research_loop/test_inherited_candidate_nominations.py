"""Inherited W nominations resolve against their exact frozen candidate pool."""
import copy
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from contextlib import contextmanager

import pytest

from execution_fixtures import execution_registry
from accepted_task_fixtures import retain_accepted_task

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
    entries=retain_accepted_task(parent,storage,identity,job)
    values={'settings.json':c.read(parent/'settings.json'),
        'native-evidence/002/result-identity.json':seal,
        f'host-history/observations/{receipt_step:03d}.json':observation}
    for relative,value in values.items():
        stored=f'inherited/origin/{relative}'
        c.write(storage/stored,value)
        entry=dict(origin_identity=identity,path=relative,storage_path=stored,
            size_bytes=(storage/stored).stat().st_size,visibility='host_proof')
        if originals.requires_host_proof_digest(entry):
            entry['content_sha256']=originals._content_digest(storage/stored)
        entries.append(entry)
    shutil.rmtree(parent)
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
            size_bytes=(storage/stored).stat().st_size,visibility='host_proof',
            content_sha256=originals._content_digest(storage/stored)))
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

    # An available author directory cannot replace missing transported proof.
    from scidiscovery.research_loop import handoff_state
    relative=f'{base}/ordinals/000000001.json'
    c.write(tmp_path/'B'/relative,dict(origin_identity=identities['A'],step=1))
    monkeypatch.delitem(source._index,('B',relative))
    with handoff_state.loading(),pytest.raises(ValueError,match='outside its retained original closure'):
        accepted_prefix.original_candidates(source,job,['run-1'])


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
@pytest.mark.parametrize('generation',['current','stat-only','unmarked'])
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
        if generation=='unmarked':
            seal.pop('candidate_reference_version',None)
            seal.pop('result_sha256',None)
        seal.pop('raw_sha256',None)
        return prepare_node(root,job,value,seal,**options)
    with monkeypatch.context() as publication:
        if generation!='current':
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
    if generation!='unmarked':
        assert seal['candidate_reference_version']==2 and isinstance(seal['result_sha256'],str)
        if generation=='stat-only':assert 'raw_sha256' not in seal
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


def _fixture_observer(tmp_path):
    """Explicit observer input; no plugin internals or scientific inference."""
    adapter=tmp_path/'fixture_observer.py'
    adapter.write_text('''import json
import sys
from pathlib import Path
request=json.load(sys.stdin)
path=Path(request['root'])/'runs/fixture.json'
rows=json.loads(path.read_text()) if path.exists() else []
known=set(request.get('known_candidates',[]))
json.dump(dict(candidates=[row for row in rows if row['id'] not in known],
    current_candidate=None,actual_submission=None,
    coverage=dict(status='complete',note='Explicit synthetic fixture observations.')),sys.stdout)
''')
    return dict(adapter=str(adapter),config={})


def _observe_candidates(root, identities, *, implementation=None):
    c.write(root/'runs/fixture.json',[dict(id=identity,label='Synthetic fixture candidate',
        implementation=implementation,evaluation_key='fixture-public',metric=.5,direction='max',
        status='ok',evidence=['runs/fixture.json']) for identity in identities])


@contextmanager
def _publication_generation(monkeypatch, generation):
    from scidiscovery.research_loop import accepted_prefix

    prepare_node=accepted_prefix.prepare_node
    def historical_prepare(root,job,value,seal,**options):
        seal.pop('candidate_reference_version',None)
        seal.pop('result_sha256',None)
        seal.pop('raw_sha256',None)
        return prepare_node(root,job,value,seal,**options)
    with monkeypatch.context() as publication:
        if generation=='unmarked':
            publication.setattr(accepted_prefix,'prepare_node',historical_prepare)
        yield


def _fork_subject(root, tmp_path, step):
    from scidiscovery.research_loop import fork_service

    c.build_job(root,step+1,'W',[step])
    child=tmp_path/'child'
    limits=dict(max_tokens=200,max_seconds=30,max_steps=2)
    plan=fork_service.preview(root,step+1,child,budget=limits)
    fork_service.create(root,step+1,child,budget=limits,expected_preview_id=plan['preview_id'],
        operation_id=f'candidate-cut-{step}')
    return child


def _assert_local_and_inherited_replay(root,child,step,field,expected,monkeypatch,*,qualify=False):
    from scidiscovery.research_loop import accepted_budget, accepted_prefix, handoff_state

    local_result=c.validate(c.workspace(root,step))
    assert local_result[field]==expected
    for instance in (root,child):
        owner=originals.node(instance,step)
        assert accepted_prefix.original_short_alias_coverage(owner,originals.source_job(owner))==(
            accepted_prefix.original_short_alias_coverage(originals.node(root,step),
                originals.source_job(originals.node(root,step))))
        seal_path=originals.source_record(owner,'result-identity.json')
        seal=c.read(seal_path)
        raw=originals.resolve_ref(owner,seal['raw_ref'])
        result=originals.resolve_ref(owner,seal['result_ref'])
        saved={path:path.read_bytes() for path in (seal_path,raw,result)}
        head=accepted_budget.read(instance)
        projected=copy.deepcopy(expected)
        if instance==child and qualify:
            if field=='candidate_recommendation':
                projected=candidate_refs.origin_candidate(owner.origin_identity,expected)
            else:
                for kind in ('representatives','extras'):
                    for row in projected.get(kind,[]):
                        if isinstance(row.get('candidate'),str):
                            row['candidate']=candidate_refs.origin_candidate(owner.origin_identity,row['candidate'])
        with monkeypatch.context() as immutable:
            immutable.setattr(accepted_prefix,'current',lambda *args,**kwargs:
                pytest.fail('Immutable replay reopened the current accepted prefix'))
            if 'raw_sha256' in seal:
                immutable.setattr(accepted_prefix,'original_candidates',lambda *args,**kwargs:
                    pytest.fail('Digest-bound choice replay scanned historical candidate events'))
            assert c.validate_original(owner)[field]==expected
            with handoff_state.scope(instance):
                facts=handoff_state.source_facts(instance,step,head=head)
                assert facts['control'][1][field]==projected
        assert all(path.read_bytes()==value for path,value in saved.items())
        damaged=c.read(result)
        text=damaged['scientific_result']
        damaged['scientific_result']=text[:-1]+('X' if text[-1]!='X' else 'Y')
        try:
            c.write(result,damaged)
            assert result.stat().st_size==seal['result_ref']['size_bytes']
            with pytest.raises(ValueError,match='Result envelope differs from author science|Sealed result envelope changed'):
                c.validate_original(owner)
            with handoff_state.scope(instance):
                with pytest.raises(ValueError,match='Result envelope differs from author science|Sealed result envelope changed'):
                    handoff_state.source_facts(instance,step,head=head)
        finally:
            result.write_bytes(saved[result])


@pytest.mark.process_e2e
@pytest.mark.parametrize('generation',['current','unmarked'])
@pytest.mark.parametrize('candidate_count',[1,2])
def test_cross_step_implementation_binding_replays_the_admitted_candidate_pool(
        tmp_path,monkeypatch,generation,candidate_count):
    from scidiscovery.research_loop import accepted_budget, accepted_prefix, accepted_search, controller
    from test_history_handoff import finish

    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Assess explicit synthetic observations.')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,['never-launched'],max_tokens=10000,max_seconds=3600,
        max_steps=8,model='fixture',reasoning_effort='high',search_policy=None,
        history_observer=_fixture_observer(tmp_path))
    identities=[f'model-{number}' for number in range(1,candidate_count+1)]
    # A second observation must conflict with an existing W1 binding. If both
    # were first observed at W2, erroneous pruning to W1 could pass trivially.
    if candidate_count==2:
        _observe_candidates(root,identities[:1],implementation='history/nodes/001/artifacts/train.py')
    finish(root,1,'W',[],files={'train.py':'def train(x): return x\n'},stage_intent='handoff')
    _observe_candidates(root,identities,implementation='history/nodes/001/artifacts/train.py')
    finish(root,2,'W',[1],stage_intent='handoff')
    prefix=accepted_prefix.current(root)
    for identity in identities:
        admitted=accepted_budget.search_row(root,accepted_search.key('candidate',identity))
        assert admitted['first_step']==(1 if candidate_count==2 and identity==identities[0] else 2)
        assert admitted['binding']['implementation_id']=='W001-I001'
    assert accepted_prefix.candidate_for_implementation(root,prefix,'W001-I001')==(
        identities[0] if candidate_count==1 else None)
    with _publication_generation(monkeypatch,generation):
        _,_,record=finish(root,3,'A',[2],recommendation='W001-I001')
    expected=identities[0] if candidate_count==1 else 'W001-I001'
    assert c.read(record/'result.json')['candidate_recommendation']==expected
    child=_fork_subject(root,tmp_path,3)
    _assert_local_and_inherited_replay(root,child,3,'candidate_recommendation',expected,
        monkeypatch,qualify=candidate_count==1)


@pytest.mark.process_e2e
@pytest.mark.parametrize('generation',['current','unmarked'])
@pytest.mark.parametrize('identity',['W001-C001','W099-C001'])
def test_exact_custom_candidate_id_wins_over_short_alias_and_apparent_future_step(
        tmp_path,capsys,monkeypatch,execution_registry,generation,identity):
    from test_cli_end_to_end_continuity import _registered_nomination_original
    from test_history_handoff import finish

    root,_,_,_= _registered_nomination_original(tmp_path,capsys,monkeypatch,
        generation='current',reference='exact',history_observer=_fixture_observer(tmp_path))
    _observe_candidates(root,[identity])
    finish(root,2,'W',[1],stage_intent='handoff')
    authored=declaration(identity)
    with _publication_generation(monkeypatch,generation):
        _,_,record=finish(root,3,'W',[2],candidate_nominations=authored,stage_intent='handoff')
    assert c.read(record/'result.json')['candidate_nominations']==authored
    child=_fork_subject(root,tmp_path,3)
    _assert_local_and_inherited_replay(root,child,3,'candidate_nominations',authored,
        monkeypatch,qualify=True)


@pytest.mark.process_e2e
@pytest.mark.parametrize('generation',['current','unmarked'])
@pytest.mark.parametrize('role',['A','W'])
def test_older_cut_without_short_alias_coverage_keeps_its_unresolved_science_in_fork(
        tmp_path,capsys,monkeypatch,execution_registry,generation,role):
    from scidiscovery.research_loop import accepted_prefix
    from test_cli_end_to_end_continuity import _registered_nomination_original
    from test_history_handoff import finish

    publish=accepted_prefix._write_once
    with monkeypatch.context() as old_cut:
        # This prefix is produced without coverage from its first publication;
        # immutable jobs, seals and results are never rewritten for the test.
        old_cut.setattr(accepted_prefix,'_write_once',lambda path,value:
            None if path.name=='candidate-short-alias-version.json' else publish(path,value))
        root,_,_,_= _registered_nomination_original(tmp_path,capsys,monkeypatch,
            generation='current',reference='exact')
        with _publication_generation(monkeypatch,generation):
            finish(root,2,role,[1],recommendation='C001' if role=='A' else None,
                candidate_nominations=declaration('C001') if role=='W' else None,
                stage_intent='handoff')
    prefix=accepted_prefix.current(root)
    assert not (root/accepted_prefix.MEMBERS/accepted_prefix._view_key(prefix)/
        'candidate-short-alias-version.json').exists()
    if role=='A':
        field='candidate_recommendation';expected='C001'
    else:
        field='candidate_nominations';expected=unresolved(declaration('C001'))
    child=_fork_subject(root,tmp_path,2)
    _assert_local_and_inherited_replay(root,child,2,field,expected,monkeypatch)


def test_legacy_immutable_full_candidate_reference_uses_bounded_point_reads(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_prefix

    prefix=accepted_prefix.empty(tmp_path,dict(goal_id='legacy'))
    prefix.update(count=1000,cutoff=1000)
    identity=prefix['branch'];base=accepted_prefix.MEMBERS+'/legacy'
    first=dict(branch=identity,origin_identity=identity,step=1,ordinal=1,
        scientific_event=dict(path='host-history/scientific-events/001.json'))
    tip=dict(origin_identity=identity,step=1000,
        seal_ref=dict(path='native-evidence/1000/result-identity.json'),
        navigation=dict(path='nodes/legacy/1000/index.json'))
    prefix['tip']=tip
    c.write(tmp_path/f'{base}/legacy/1000.json',dict(tip,branch=identity,ordinal=1000))
    c.write(tmp_path/f'{base}/legacy/001.json',first)
    c.write(tmp_path/f'{base}/logical/001.json',dict(origin_identity=identity))
    row=dict(first_step=1,origin_identity=identity,observation=dict(id='retained-model'),
        public_reference='W001-C001/artifacts/model.bin')
    c.write(tmp_path/'host-history/scientific-events/001.json',dict(kind='scientific_seal',
        step=1,index_updates={'search/candidate/retained-model':dict(current=row)}))
    owner=originals.NodeSource(identity,1001,str(tmp_path),tmp_path)
    job=dict(role='W',step=1001,worker_view_version=1,history=dict(prefix=prefix))
    reads=[];read=c.read
    def counted(path):
        reads.append(Path(path))
        return read(path)
    monkeypatch.setattr(c,'read',counted)
    rows=accepted_prefix.original_candidates(owner,job,['W001-C001/artifacts/model.bin'])
    assert rows=={'retained-model':row}
    assert len(reads)<=5
    assert not any(path.parent.name=='ordinals' for path in reads)


def test_null_candidate_reference_does_not_load_a_prefix_or_fork_input_mapping(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_prefix

    job=dict(role='A',step=2,worker_view_version=1,history=dict(prefix=dict(count=1,cutoff=1)))
    def unexpected(*args,**kwargs):
        pytest.fail('An absent candidate reference performed candidate resolution')
    monkeypatch.setattr(candidate_refs,'_input_mapping',unexpected)
    monkeypatch.setattr(accepted_prefix,'candidate',unexpected)
    assert candidate_refs.resolve_reference(tmp_path,job,None) is None


def test_exact_prior_raw_c001_identity_is_not_replaced_by_the_current_call_alias(tmp_path,monkeypatch):
    _,_,_,call,_=frozen_source(tmp_path,monkeypatch)
    job=dict(role='W',step=2,worker_view_version=1,history=dict(prefix=dict(count=1,cutoff=1)))
    row=dict(first_step=1,observation=dict(id='C001'),public_reference='C001')
    facts=dict(job=job,observation=dict(managed_calls=[call]),candidate_rows={'C001':row},
        candidate_short_aliases=True)
    authored=declaration('C001')
    assert candidate_refs.control_payload(job,dict(candidate_nominations=authored),root=tmp_path,
        source_facts=facts)['candidate_nominations']==authored


def test_unknown_transported_short_coverage_accepts_only_whole_historical_projections(tmp_path):
    from scidiscovery.research_loop import accepted_prefix

    prefix=accepted_prefix.empty(tmp_path,dict(goal_id='origin'))
    prefix.update(count=1,cutoff=1)
    job=dict(role='W',step=2,worker_view_version=1,direct_refs=[],history=dict(prefix=prefix))
    rows={identity:dict(first_step=1,origin_identity=prefix['branch'],observation=dict(id=identity),
        public_reference=f'W001-C{number:03d}/artifacts/model.bin')
        for number,identity in enumerate(('retained-one','retained-two'),1)}
    facts=dict(job=job,observation=dict(managed_calls=[]),candidate_rows=rows,
        candidate_short_aliases=None)
    authored=dict(candidate_nominations=dict(representatives=[],gaps=[],extras=[
        dict(candidate=reference,reason='Retained fixture choice') for reference in ('C001','C002')]))
    projections=[]
    for coverage in (True,False):
        payload=candidate_refs.control_payload(job,authored,root=tmp_path,
            source_facts=dict(facts,candidate_short_aliases=coverage),version=1)
        projected=c.result_projection(job,payload)
        seal=dict(result_ref=dict(size_bytes=len(c._projection_bytes(projected))))
        assert c._sealed_control(job,authored,seal,projected,root=tmp_path,source_facts=facts)==payload
        projections.append(projected)
    assert [row['candidate'] for row in projections[0]['candidate_nominations']['extras']]==[
        'retained-one','retained-two']
    assert [row['candidate'] for row in projections[1]['candidate_nominations']['extras']]==[None,None]
    spliced=copy.deepcopy(projections[0])
    spliced['candidate_nominations']['extras'][1]['candidate']=None
    seal=dict(result_ref=dict(size_bytes=len(c._projection_bytes(spliced))))
    with pytest.raises(ValueError,match='Result envelope differs from author science'):
        c._sealed_control(job,authored,seal,spliced,root=tmp_path,source_facts=facts)


@pytest.mark.process_e2e
@pytest.mark.parametrize('role',['A','W'])
@pytest.mark.parametrize('generation,tamper',[('current','replace'),('current','remove'),('unmarked','remove')])
def test_seal_rejects_raw_choice_tampering_in_local_and_fork_replay(
        tmp_path,monkeypatch,role,generation,tamper):
    from scidiscovery.research_loop import accepted_budget, controller, handoff_state
    from test_history_handoff import finish

    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Retain the exact authored fixture choice.')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,['never-launched'],max_tokens=10000,max_seconds=3600,
        max_steps=6,model='fixture',reasoning_effort='high',search_policy=None,
        history_observer=_fixture_observer(tmp_path))
    _observe_candidates(root,['C001'])
    finish(root,1,'W',[],stage_intent='handoff')
    with _publication_generation(monkeypatch,generation):
        finish(root,2,role,[1],recommendation='C001' if role=='A' else None,
            candidate_nominations=declaration('C001') if role=='W' else None,
            stage_intent='handoff')
    child=_fork_subject(root,tmp_path,2)
    field='candidate_recommendation' if role=='A' else 'candidate_nominations'
    for instance in (root,child):
        owner=originals.node(instance,2)
        seal_path=originals.source_record(owner,'result-identity.json')
        seal=c.read(seal_path)
        assert ('raw_sha256' in seal)==(generation=='current')
        raw=originals.resolve_ref(owner,seal['raw_ref'])
        result=originals.resolve_ref(owner,seal['result_ref'])
        saved={path:path.read_bytes() for path in (seal_path,raw,result)}
        original=c.read(raw)
        raw_stat=raw.stat()
        if tamper=='remove':
            original.pop(field)
        elif role=='A':
            assert original[field]=='C001'
            original[field]='C002'
        else:
            assert original[field]['representatives'][0]['candidate']=='C001'
            original[field]['representatives'][0]['candidate']='C002'
        head=accepted_budget.read(instance)
        try:
            changed=(json.dumps(original,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            assert len(changed)<=len(saved[raw])
            raw.chmod(raw_stat.st_mode | 0o200)
            raw.write_bytes(changed+b' '*(len(saved[raw])-len(changed)))
            os.utime(raw,ns=(raw_stat.st_atime_ns,raw_stat.st_mtime_ns))
            assert raw.stat().st_size==seal['raw_ref']['size_bytes']
            assert result.read_bytes()==saved[result]
            if instance==root:
                with pytest.raises(ValueError):
                    c.validate(c.workspace(root,2))
            with pytest.raises(ValueError):
                c.validate_original(owner)
            with handoff_state.scope(instance):
                with pytest.raises(ValueError):
                    handoff_state.source_facts(instance,2,head=head)
            assert result.read_bytes()==saved[result] and seal_path.read_bytes()==saved[seal_path]
        finally:
            raw.write_bytes(saved[raw])
            os.utime(raw,ns=(raw_stat.st_atime_ns,raw_stat.st_mtime_ns))
            raw.chmod(raw_stat.st_mode)


@pytest.mark.process_e2e
@pytest.mark.parametrize('covered',[True,False])
def test_new_nested_forks_preserve_proven_original_short_alias_coverage(tmp_path,monkeypatch,covered):
    from scidiscovery.research_loop import accepted_prefix
    from test_cli_end_to_end_continuity import _prepare_w_instance
    from test_history_handoff import finish

    write_once=accepted_prefix._write_once
    with monkeypatch.context() as publication:
        if not covered:
            publication.setattr(accepted_prefix,'_write_once',lambda path,value:
                None if path.name=='candidate-short-alias-version.json' else write_once(path,value))
        root=_prepare_w_instance(tmp_path)
        finish(root,1,'W',[],stage_intent='handoff')
        with _publication_generation(monkeypatch,'unmarked'):
            finish(root,2,'W',[1],candidate_nominations=declaration('C001'),stage_intent='handoff')
    child=_fork_subject(root,tmp_path,2)
    owner=originals.node(child,2)
    assert accepted_prefix.original_short_alias_coverage(owner,originals.source_job(owner)) is covered
    job_entry=owner._index[(originals.identity_key(owner.origin_identity),'jobs/002.json')][0]
    assert job_entry['candidate_short_alias_coverage']['covered'] is covered
    finish(child,3,'W',[2],stage_intent='handoff')
    nested=tmp_path/'nested';nested.mkdir()
    grandchild=_fork_subject(child,nested,3)
    inherited=originals.node(grandchild,2)
    assert accepted_prefix.original_short_alias_coverage(inherited,originals.source_job(inherited)) is covered
    # The receiver has its own current coverage. It cannot replace the
    # ancestor's captured absence or presence when that original is replayed.
    current=accepted_prefix.current(grandchild)
    marker=grandchild/accepted_prefix.MEMBERS/accepted_prefix._view_key(current)/'candidate-short-alias-version.json'
    assert marker.exists()
    assert c.validate_original(inherited)['candidate_nominations']==c.validate_original(owner)['candidate_nominations']


@pytest.mark.parametrize('captured',[True,False,None,'legacy'])
def test_transported_coverage_is_a_point_fact_and_older_missing_evidence_stays_unknown(
        tmp_path,monkeypatch,captured):
    from scidiscovery.research_loop import accepted_prefix

    prefix=accepted_prefix.empty(tmp_path,dict(goal_id='origin'));prefix.update(count=1,cutoff=1)
    identity=prefix['branch']
    entry=dict(origin_identity=identity,path='jobs/002.json',storage_path='inherited/origin/jobs/002.json',
        size_bytes=1,visibility='host_proof')
    if captured!='legacy':
        entry['candidate_short_alias_coverage']=dict(version=1,branch=identity,
            namespace=accepted_prefix._view_key(prefix),covered=captured)
    entries=[entry]
    if captured is True:
        relative=f'{accepted_prefix.MEMBERS}/origin/candidate-short-alias-version.json'
        stored='inherited/origin/'+relative
        c.write(tmp_path/stored,dict(version=1))
        entries.append(dict(origin_identity=identity,path=relative,storage_path=stored,
            size_bytes=(tmp_path/stored).stat().st_size,visibility='host_proof'))
    source=originals.NodeSource(identity,2,str(tmp_path),tmp_path,tuple(entries))
    job=dict(role='W',step=2,worker_view_version=1,history=dict(prefix=prefix))
    reads=[];read=c.read
    def retained_only(path):
        reads.append(Path(path))
        assert Path(path).is_relative_to(tmp_path/'inherited')
        return read(path)
    monkeypatch.setattr(c,'read',retained_only)
    assert accepted_prefix.original_short_alias_coverage(source,job) is (
        None if captured=='legacy' else captured)
    assert len(reads)==(1 if captured is True else 0)


@pytest.mark.parametrize('covered,marker',[
    (True,'missing'),(True,'malformed'),(False,'valid'),(False,'malformed'),
    (None,'valid'),(None,'malformed'),
])
def test_transported_coverage_rejects_missing_malformed_or_contradictory_marker(
        tmp_path,covered,marker):
    from scidiscovery.research_loop import accepted_prefix

    prefix=accepted_prefix.empty(tmp_path,dict(goal_id='origin'));prefix.update(count=1,cutoff=1)
    identity=prefix['branch'];namespace=accepted_prefix._view_key(prefix)
    entry=dict(origin_identity=identity,path='jobs/002.json',storage_path='inherited/origin/jobs/002.json',
        size_bytes=1,visibility='host_proof',candidate_short_alias_coverage=dict(
            version=1,branch=identity,namespace=namespace,covered=covered))
    entries=[entry]
    if marker!='missing':
        relative=f'{accepted_prefix.MEMBERS}/{namespace}/candidate-short-alias-version.json'
        stored='inherited/origin/'+relative
        c.write(tmp_path/stored,dict(version=1 if marker=='valid' else 2))
        entries.append(dict(origin_identity=identity,path=relative,storage_path=stored,
            size_bytes=(tmp_path/stored).stat().st_size,visibility='host_proof'))
    source=originals.NodeSource(identity,2,str(tmp_path),tmp_path,tuple(entries))
    job=dict(role='W',step=2,worker_view_version=1,history=dict(prefix=prefix))
    with pytest.raises(ValueError,match='coverage contradicts|index version changed'):
        accepted_prefix.original_short_alias_coverage(source,job)
