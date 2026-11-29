"""Current readiness/refusal contracts; fixtures never invoke a model or solver."""
import copy
import base64
import json
from pathlib import Path
import traceback
import zlib

import pytest

from scidiscovery.research_loop import (
    accepted_budget, budget, contracts as c, controller, delivery, delivery_review, handoff_state,
    native, role_share, supervision,
)
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_decision_contract import REQUEST
from test_direction_supervision_routing import facts
from test_history_handoff import finish
from test_worker_led_strategy import instance, publish, chain
from execution_fixtures import execution_registry, remote_registry


@pytest.mark.process_e2e
def test_default_review_resume_cold_frontier_admits_new_managed_run_and_new_work_is_due(tmp_path,monkeypatch,remote_registry):
    """Synthetic adapter originals exercise real admission; no model or scientific qualification."""
    from test_adaptive_a_budget import _publish_synthetic
    from test_nonlocal_execution_observation import case, research
    from scidiscovery.research_loop import execution, experiments as e, search
    root,worker,config,_=case(tmp_path,monkeypatch)
    selected=c.settings(root)
    assert selected['search_policy'] is not None
    assert selected['supervision_policy']==supervision.policy()
    package=c.workspace(root,2)/'code/opaque-original'
    package.write_bytes(b'Synthetic remote input; no solver or efficacy claim.\n')
    original_calls=[]
    for number in range(1,5):
        result=e.dispatch(config,package,new=True,mechanism=research(root,str(number)))
        assert result['status']=='known_success',result
        original_calls.append(e.Records(config).directory(result['call_id'])/'accepted.json')
    record=execution.record(root,2);intent=c.read(record/'native-intent.json')
    _publish_synthetic(root,worker,tokens=1100,intent=intent)
    c.seal_result(root,2)
    facts=controller._supervision_facts(root,selected)
    before=accepted_budget.read(root)['search']['supervision']
    assert before['adaptive']['receipts']==4 and before['investment']['total_calls']==4
    assert supervision.due(facts['summary'],budget_facts=facts['budget_facts'])['automatic_allowed']
    assessor=review(root)
    assert assessor.get('supervision_request') is None
    publish(root,assessor,action='resume_research',request=copy.deepcopy(REQUEST))
    covered=accepted_budget.read(root)['search']['supervision']
    assert covered['adaptive']['covered_receipts']==4
    assert covered['investment']['covered_calls']==4 and covered['investment']['total_calls']==4
    assert covered['adaptive']['last_completion']['tokens']==1120
    assert covered['automatic_reviews']==before['automatic_reviews']==0
    assert covered['adaptive']['automatic_cost']==before['adaptive']['automatic_cost']
    assert 'supervision_result' not in c.read(execution.raw(root,3))
    originals={path:path.read_bytes() for path in original_calls}
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),assessor,1,2)
    controller._save_route(root,3,route,resumed=None)
    recovered=accepted_budget.read(root)
    assert recovered['search']['supervision']==covered
    saved=controller._saved_route(root,first_step=1,resumed=None,head=recovered)
    assert saved['route']['role']=='W' and saved['supervision_request'] is None
    resumed=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction)
    current=execution.record(root,4)
    anchor=budget.accept_node(root,resumed)
    # Match the production/initial-worker intent shape: no node target means
    # the budget owner returns no slice, so retain only its real search anchor.
    anchors=(dict(budget_slice=anchor) if anchor is not None else
        dict(search_slice=search.accept(root,resumed)))
    fresh_intent=dict(task_ref=c.record_ref(root/'jobs/004.json'),**anchors)
    c.write(current/'native-intent.json',fresh_intent)
    accepted_budget.accept_native(root,4,current,fresh_intent)
    meter=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)
    c.write(current/'usage.json',meter)
    c.write(current/'usage-observation.json',dict(coverage='terminal',source='turn.completed',tokens=meter))
    next_config=e.configure(root,4,'remote_execution:fixture',{},c.workspace(root,4)/'work/experiment-config.json')
    admission=c.read(budget._review_directory(root,resumed)/'review.json')
    assert admission['reason'] is None and not admission['pending']
    assert not e.review_status(next_config)['requested']
    code=c.workspace(root,4)/'code';code.mkdir(exist_ok=True)
    payload=code/'independent';payload.write_bytes(b'An independent synthetic request.\n')
    declaration=dict(declarations=[dict(mechanism_ref='w004.new',action='declare',
        question='Which retained observation distinguishes the new question?',exploration=False)],
        mechanism_ref='w004.new',experiment_question=dict(question='Observe this independent request.',
            change_criterion='A different observation changes the next decision.'))
    first=e.dispatch(next_config,payload,new=True,mechanism=declaration)
    assert first['status']=='known_success',first
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    # Further genuinely new work plus a completed consumption interval becomes
    # eligible again; the accepted assessment did not reset any global budget.
    _publish_synthetic(root,resumed,tokens=1100,intent=fresh_intent)
    c.seal_result(root,4)
    later=controller._supervision_facts(root,selected)
    due=supervision.due(later['summary'],budget_facts=later['budget_facts'])
    assert due['fresh_input'] and due['automatic_allowed']
    assert later['summary']['supervision']['investment']['total_calls']==5
    assert later['summary']['supervision']['investment']['covered_calls']==4
    assert native.usage(root)['observed_tokens']==2220


def current_instance(tmp_path):
    return instance(tmp_path,strategy=3)


def gated_instance(tmp_path):
    return instance(tmp_path,strategy=3,delivery_review_policy=dict(rework_enabled=True))


@pytest.mark.parametrize('extra',[{},dict(role='H'),dict(role='A'),dict(role='E'),
    dict(role='A',formal_review=dict(request='frozen-independent-review')),
    dict(role='A',final_only=True)])
def test_enabled_policy_rejects_missing_or_null_state_in_every_local_task_scope(extra):
    job=dict(dict(step=1,role='W',research_strategy_version=3,direct_refs=[]),**extra)
    selected=delivery_review.policy(dict(rework_enabled=True))
    for original in (job,dict(job,delivery_review_state=None)):
        with pytest.raises(ValueError,match='requires its immutable state'):
            delivery_review.validate_state_parent(original,sources={},selected=selected)
        for legacy_policy in (None,delivery_review.policy()):
            delivery_review.validate_state_parent(original,sources={},selected=legacy_policy)


def test_enabled_built_job_cannot_drop_state_at_real_input_validation(tmp_path):
    root=gated_instance(tmp_path)
    job=c.build_job(root,1,'W',[])
    assert job['delivery_review_state']['resume_research_used']==0
    stripped=dict(job);stripped.pop('delivery_review_state')
    selected=c.settings(root)
    with pytest.raises(ValueError,match='requires its immutable state'):
        c.load_validated_input_facts(root,c.workspace(root,1),stripped,base=selected,
            policy=selected,head=accepted_budget.read(root))


@pytest.mark.parametrize('selected',[None,{},dict(rework_enabled=False)])
def test_disabled_rework_gate_keeps_ordinary_task_and_all_original_review_choices(tmp_path,monkeypatch,selected):
    root=instance(tmp_path,strategy=3,delivery_review_policy=selected);chain(root)
    snapshot=budget._snapshot
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=1.))
    job=review(root)
    assert 'delivery_review_state' not in job
    assert 'delivery_review_state' not in c.read_job(root/'jobs/002.json')
    assert c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']==[
        'deliver','finish','resume_research','continue_w']
    result=dict(next_action='resume_research',decision_request=REQUEST)
    assert controller._route(root,3,'A',result,job,1,2).role=='W'


@pytest.mark.parametrize('remaining,total,closed',[(899.,3600.,True),(900.,3600.,False),
    (1499.,10000.,True),(1500.,10000.,False)])
def test_frozen_rework_window_closes_both_actions_and_replays_without_clock_read(
        tmp_path,monkeypatch,remaining,total,closed):
    from scidiscovery.research_loop import decision
    root=gated_instance(tmp_path);chain(root)
    snapshot=budget._snapshot
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=remaining,max_seconds=total))
    job=review(root)
    window=job['delivery_review_state']['window']
    assert window==dict(seconds_remaining=remaining,total_seconds=total,rework_seconds=max(900.,.15*total))
    choices=c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']
    assert ('resume_research' not in choices)==closed
    assert ('continue_w' not in choices)==closed
    assert job['role_purpose_instruction'].count(c.guidance.DELIVERY_CANDIDATE_COMPARISON)==1
    from scidiscovery.research_loop import budget_notice
    notice=budget_notice.closeout_notice(job,{},dimension='time',target_reached=False,
        shared_reached=False,delivery_rework_closed=closed)
    if closed:
        assert 'exact deliver or reject all with finish' in notice['text']
        assert 'resume_research' not in notice['text']
    else:
        assert notice is None
    raw=(root/'jobs/003.json').read_bytes()
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:pytest.fail('Frozen job replay must not resample time'))
    assert review(root)==job and (root/'jobs/003.json').read_bytes()==raw
    for action in ('continue_w','resume_research'):
        if closed:
            with pytest.raises(OutputRepairRequired,match='deliver or finish'):
                decision.require_request(job,dict(next_action=action,decision_request=REQUEST,scientific_result='A retained gap.'))
            with pytest.raises(ValueError,match='rework is closed'):
                controller._route(root,3,'A',dict(next_action=action),job,1,2)


def test_resume_research_count_survives_ordinary_w_and_caps_both_returns(tmp_path):
    root=gated_instance(tmp_path);chain(root)
    for source,step,used in ((2,3,0),(4,5,1),(6,7,2)):
        job=review(root,step=step,source=source,parents=[1,source])
        state=job['delivery_review_state']
        assert state['lineage_known'] and state['resume_research_used']==used
        choices=c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']
        if used==2:
            assert choices==['deliver','finish']
            return
        publish(root,job,action='resume_research',request=copy.deepcopy(REQUEST))
        route=controller._route(root,step,'A',handoff_state.read_sealed(root,step),job,1,source)
        controller._save_route(root,step,route,resumed=None)
        recovered=controller._saved_route(root,first_step=1,resumed=None,head=accepted_budget.read(root))
        assert recovered['route']['role']=='W'
        worker=c.build_job(root,step+1,'W',list(route.parents),instruction=route.instruction)
        assert worker['delivery_review_state']['resume_research_used']==used+1
        finish(root,step+1,'W',list(route.parents),stage_intent='decision')


def test_unknown_lineage_retains_known_counter_lower_bound_without_inventing_exhaustion():
    selected=delivery_review.policy(dict(rework_enabled=True))
    ancestor=dict(step=1,role='W',research_strategy_version=3,direct_refs=[])
    ancestor['delivery_review_state']=delivery_review.freeze_state(ancestor,sources={},selected=selected,
        limits=dict(max_seconds=3600,seconds_remaining=3600))
    ancestor['delivery_review_state']['resume_research_used']=1
    job=dict(step=4,role='A',research_strategy_version=3,direct_refs=[dict(path='inputs/parents/001/conclusion.json')],
        evidence_return=delivery_review.make('delivery_review',1,0))
    sources={1:dict(job=ancestor,payload=dict(stage_intent='decision'))}
    job['delivery_review_state']=delivery_review.freeze_state(job,sources=sources,selected=selected,
        limits=dict(max_seconds=3600,seconds_remaining=3000))
    assert job['delivery_review_state']['lineage_known'] is False
    assert job['delivery_review_state']['resume_research_used']==1
    assert delivery_review.rework_reason(job) is None
    delivery_review.validate_state_parent(job,sources=sources,selected=selected)
    job['delivery_review_state']['resume_research_used']=0
    with pytest.raises(ValueError,match='parent lineage'):
        delivery_review.validate_state_parent(job,sources=sources,selected=selected)


@pytest.mark.parametrize('action',['resume_research','continue_w'])
@pytest.mark.parametrize('legacy',[False,True],ids=['new-gap-state','frozen-v1-state'])
def test_final_budget_resume_keeps_exact_a_advice_and_rework_lineage_across_skipped_step(
        tmp_path,monkeypatch,action,legacy):
    from scidiscovery.research_loop import accepted_prefix, execution
    root=gated_instance(tmp_path)
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action=action,request=copy.deepcopy(REQUEST))
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,'delivery_review_rework_window',final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    assert budget.normal_resume(root)['first_step']==4
    freeze=delivery_review.freeze_state
    def frozen_v1(job,**kwargs):
        state=freeze(job,**kwargs)
        state.update(version=1,lineage_known=False)
        return state
    with monkeypatch.context() as old_producer:
        if legacy:old_producer.setattr(delivery_review,'freeze_state',frozen_v1)
        worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
            evidence_return=route.evidence_return)
    state=worker['delivery_review_state']
    assert state['version']==(1 if legacy else 2)
    assert state['lineage_known'] is not legacy
    assert state['resume_research_used']==int(action=='resume_research')
    assert state['rework_window_seconds']==900.
    task=c.read(c.workspace(root,4)/'science-task.json')
    if legacy:
        assert 'worker_continuation' not in worker and 'delivery_context' not in worker
        paths=[root/'jobs/004.json',c.workspace(root,4)/'science-task.json']
        originals={path:path.read_bytes() for path in paths}
        with monkeypatch.context() as readonly:
            readonly.setattr(c,'write',lambda *a,**kw:pytest.fail('Frozen v1 validation wrote an original'))
            readonly.setattr(budget,'_snapshot',lambda *a,**kw:pytest.fail('Frozen v1 validation resampled time'))
            facts=c.load_validated_input_facts(root,c.workspace(root,4),worker,base=c.settings(root),
                policy=c.settings(root,worker),head=accepted_budget.read(root))
            ref=next(row for row in worker['direct_refs'] if row['path']=='inputs/parents/002/conclusion.json')
            _,public=c._parent_public(worker,ref,source=facts['sources'][2])
            view=c._parent_view(worker,ref,source=dict(facts=facts['sources'][2],public=public,
                member=accepted_prefix.member(root,worker['history']['prefix'],2)))
            assert view==next(row for row in task['parents'] if row['conclusion']==ref['path'])
            assert 'relation' not in view and 'decision_request' not in view
        assert c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
            evidence_return=route.evidence_return)==worker
        assert all(path.read_bytes()==value for path,value in originals.items())
        return
    assert worker['worker_continuation']['requester_step']==1
    assert worker['worker_continuation']['advice_step']==2
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert advice['conclusion']=='inputs/parents/002/conclusion.json'
    assert advice['decision_request']==REQUEST and advice['next_action']==action
    c._validate_inputs(root,c.workspace(root,4),worker)
    finish(root,4,'W',list(route.parents),stage_intent='decision')
    following=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,None,1)
    final=c.build_job(root,5,'A',list(following.parents),instruction=following.instruction,
        evidence_return=following.evidence_return)
    assert final['delivery_review_state']['lineage_known']
    assert final['delivery_review_state']['resume_research_used']==int(action=='resume_research')


def test_rework_admission_is_rechecked_only_for_fresh_w_not_accepted_work_or_handoff(tmp_path,monkeypatch):
    root=gated_instance(tmp_path);chain(root)
    assessor=review(root);publish(root,assessor,action='resume_research',request=copy.deepcopy(REQUEST))
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),assessor,1,2)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction)
    anchor=budget.accept_node(root,worker)
    intent=dict(task_ref=c.record_ref(root/'jobs/004.json'),budget_slice=anchor)
    record=c.host_record(c.workspace(root,4))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,4,record,intent)
    snapshot=budget._snapshot
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=899.))
    assert budget.node_admission(root,worker)=='delivery_review_rework_window'
    assert budget.node_admission(root,worker,intent=intent) is None
    with pytest.raises(budget.NodeBudgetUnavailable,match='delivery_review_rework_window'):
        budget.accept_node(root,worker)
    # An already accepted W can finish and hand its context off under the
    # ordinary research wall; this is not another A-authorized return.
    finish(root,4,'W',list(route.parents),stage_intent='handoff',preserve_native_intent=True)
    following=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,1,2)
    next_worker=c.build_job(root,5,'W',list(following.parents),instruction=following.instruction)
    assert 'rework_window_seconds' not in next_worker['delivery_review_state']
    assert budget.node_admission(root,next_worker) is None


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_crossing_window_after_accepted_a_uses_protected_final_without_new_w(tmp_path,monkeypatch,action):
    root=gated_instance(tmp_path);chain(root)
    job=review(root);publish(root,job,action=action,request=copy.deepcopy(REQUEST))
    snapshot=budget.snapshot
    monkeypatch.setattr(budget,'snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=899.))
    calls=[]
    def conclude(root,step,**kwargs):
        final=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert final['role']=='A' and final['final_only']
        calls.append(step);publish(root,final,action='finish')
    monkeypatch.setattr(controller,'_native_call',conclude)
    result=controller.run(root)
    assert result['reason']=='scientific_delivery_declined'
    assert calls==[4] and c.read(root/'jobs/004.json')['role']=='A'
    assert not (root/'jobs/005.json').exists()


def review(root,step=3,source=2,used=0,parents=None):
    return c.build_job(root,step,'A',parents or [1,source],
        evidence_return=delivery_review.make('delivery_review',source,used))


def legacy_finish_original(tmp_path,monkeypatch):
    """Relocate only fixture IO; retain every authored byte and reference.

    The current fork contract retains scientific locators. This small fixture
    supplies those exact synthetic originals from a frozen byte map so tests
    never depend on the generator's /tmp namespace or repository Git objects.
    """
    from scidiscovery.research_loop import originals
    document=json.loads((Path(__file__).parent/'fixtures/final_a_legacy_finish.json').read_bytes())
    assert document['schema']=='b04_legacy_scientific_original.v1' and document['encoding']=='zlib+base64'
    archive=json.loads(zlib.decompress(base64.b64decode(document['archive_b64'])))
    manifest=archive['manifest'];identity=manifest['source']['origin_identity']
    origin=manifest['origins'][originals.identity_key(identity)]['original_root']
    # A fresh empty receiver owns its real control settings. The fixture's old
    # settings remain exact source originals inside the separate frozen map.
    root=current_instance(tmp_path/'receiver');store=root/originals.FORK_DIRECTORY
    c.write(root/originals.MANIFEST,manifest)
    locations={}
    for item in archive['files']:
        path=store/item['path'];path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(base64.b64decode(item['data_b64']))
        locations[item['path']]=path
    science={}
    for number,(locator,body) in enumerate(archive['scientific_originals'].items()):
        path=root/'fixture-science'/str(number);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(base64.b64decode(body));science[locator]=path
    entries={entry['path']:entry for entry in manifest['entries'] if entry['origin_identity']==identity}
    bindings={key.split(':',1)[1]:science[locator] for key,locator in archive['scientific_bindings'].items()}
    # Historical jobs retain their own exact logical input aliases. Bind each
    # only to the same declared global/source or parent already in this map.
    for entry in manifest['entries']:
        if entry['origin_identity']!=identity or not entry['path'].startswith('jobs/'):continue
        job=c.read(locations[entry['storage_path']]);step=job['step']
        for item in job['global_materials']:
            bindings[f'project/nodes/{step:03d}/'+item['path']]=science[item['source']]
        for item in job['direct_refs']:
            target=archive['scientific_bindings'][originals.identity_key(identity)+':project/nodes/004/'+item['path']]
            bindings[f'project/nodes/{step:03d}/'+item['path']]=science[target]
    resolve=originals.resolve_ref
    def fixture_resolve(source,ref,*,context=None):
        if source.origin_identity!=identity:return resolve(source,ref,context=context)
        if ref.get('origin_identity',identity)!=identity:
            raise ValueError('Fixture original origin changed')
        raw=Path(ref['path'])
        if raw.is_absolute() and not raw.is_relative_to(origin):
            if str(raw) not in science:raise ValueError('Fixture scientific original is absent')
            path=science[str(raw)];expected=ref
        else:
            logical=originals.relative(raw.relative_to(origin).as_posix() if raw.is_absolute() else str(raw))
            entry=entries.get(logical)
            if logical in bindings:
                path=bindings[logical];expected=entry or ref
            elif entry is not None and entry['visibility'] not in {'scientific_input','historical_science','private_snapshot'}:
                path=locations[entry['storage_path']];expected=entry
            else:raise ValueError('Fixture original binding is absent')
        if ('size_bytes' in ref and path.stat().st_size!=ref['size_bytes']
                or 'size_bytes' in expected and path.stat().st_size!=expected['size_bytes']):
            raise ValueError('Fixture original size changed')
        return path
    monkeypatch.setattr(originals,'resolve_ref',fixture_resolve)
    # Virtual fixture IO preserves the captured generation only while both the
    # complete frozen bytes and the hydration's real generation remain intact.
    # Changed files return their real proof for the production identity check.
    from scidiscovery.research_loop import experiments
    proof=experiments.proof;generations={}
    for entry in manifest['entries']:
        if not entry['path'].endswith('/result-identity.json'):continue
        ref=c.read(locations[entry['storage_path']])['raw_ref']
        if 'file_stat' not in ref:continue
        path=science[ref['path']]
        generations[path]=(proof(path)['file_stat'],path.read_bytes(),ref['file_stat'])
    def fixture_proof(path,*args,**kwargs):
        value=proof(path,*args,**kwargs);saved=generations.get(Path(path))
        if saved is not None and value['file_stat']==saved[0] and Path(path).read_bytes()==saved[1]:
            value=dict(value,file_stat=saved[2])
        return value
    monkeypatch.setattr(experiments,'proof',fixture_proof)
    return root,originals.node(root,3),manifest


def test_pre_rule_finish_original_validates_and_survives_real_sealed_and_fork_consumers(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_prefix, decision, fork_sources, originals, instance_science
    root,source,manifest=legacy_finish_original(tmp_path,monkeypatch)
    before={name:originals.source_record(source,name).read_bytes() for name in
        ('science-output.json','result.json','result-identity.json')}
    with monkeypatch.context() as immutable:
        immutable.setattr(accepted_prefix,'current',lambda *args,**kwargs:
            pytest.fail('Immutable legacy validation reopened the receiver accepted prefix'))
        original=c.validate_original(source)
    assert original['next_action']=='finish' and original['candidate_recommendation']=='retained-invalid'
    monkeypatch.setattr(decision,'require_request',lambda *args:pytest.fail('Existing science must not renew fresh output admission'))
    assert handoff_state.read_sealed(root,3)==original
    with instance_science.science(root,3) as stream:
        assert stream.stream.read()==before['science-output.json']
    closure=fork_sources._Closure()
    closure.sealed(source,dict(path='native-evidence/003/result-identity.json'))
    assert any(row['path']=='native-evidence/003/science-output.json' for row in closure.entries.values())
    plan=dict(manifest,source_root=str(root),entries=list(closure.entries.values()),
        source_paths=closure.paths,blocked_reasons=[])
    copied=fork_sources.copy_source(plan,tmp_path/'copied-controls')
    assert [{key:value for key,value in row.items() if key!='content_sha256'} for row in copied['entries']]==plan['entries']
    assert all('content_sha256' in row for row in copied['entries']
        if row['visibility']=='host_proof'
        and row['path'] not in {'settings.json','settings-identity.json'}
        and Path(row['path']).name!='native.jsonl')
    assert {name:originals.source_record(source,name).read_bytes() for name in before}==before


@pytest.mark.parametrize('tamper',['bytes','reference','missing'])
def test_pre_rule_finish_original_still_rejects_tampering(tmp_path,monkeypatch,tamper):
    from scidiscovery.research_loop import originals
    _,source,_=legacy_finish_original(tmp_path,monkeypatch)
    if tamper in {'bytes','missing'}:
        path=originals.source_record(source,'science-output.json')
        if tamper=='missing':path.unlink()
        else:
            original=path.read_bytes();changed=original.replace(b'Legacy',b'Tamper',1)
            assert changed!=original and len(changed)==len(original)
            path.write_bytes(changed)
    else:
        path=originals.source_record(source,'result-identity.json');seal=c.read(path)
        seal['job_ref']['path']=seal['job_ref']['path'].replace('/003.json','/999.json');c.write(path,seal)
    if tamper=='missing':
        with pytest.raises(FileNotFoundError):c.validate_original(source)
    else:
        with pytest.raises(ValueError,match='changed|differs'):c.validate_original(source)


def test_legacy_fixture_never_falls_back_to_unfrozen_generator_path(tmp_path,monkeypatch):
    from scidiscovery.research_loop import originals
    _,source,_=legacy_finish_original(tmp_path,monkeypatch)
    with pytest.raises(ValueError,match='binding is absent'):
        originals.resolve_ref(source,dict(path='native-evidence/003/unfrozen.json'))


def test_prepared_final_declines_with_candidate_inventory_and_seals(tmp_path,monkeypatch):
    root=current_instance(tmp_path);chain(root)
    budget.begin_closeout(root,2,3,'Fixture exhausted FINAL',final_only=True)
    job=c.build_job(root,3,'A',[1,2],final_report=dict(source_cutoff=2,stopped_original=None))
    # The response contract depends only on the frozen candidate inventory;
    # availability never changes a current final assessor's right to reject all.
    with_candidates=dict(job,delivery_sources=dict(items=[dict(candidate_id='retained-invalid')]))
    assert c.result_schema('A',**c.response_options(with_candidates))['properties']['next_action']['enum']==['deliver','finish']
    payload=publish(root,job,action='finish',candidate=None,
        science='Every candidate fails the original validation object; no candidate is accepted.')
    monkeypatch.setattr(delivery,'prepare_binding',lambda *args: pytest.fail('Refusal must not bind delivery'))
    monkeypatch.setattr(delivery,'invoke',lambda *args,**kwargs: pytest.fail('Refusal has no adapter effect'))
    result=controller._final_a_result(root,job,payload)
    assert result['reason']=='scientific_delivery_declined'
    assert result['submission_result']['status']=='unsubmitted'
    assert not budget.closeout_state(root)['actions']


@pytest.mark.process_e2e
@pytest.mark.parametrize('scope',['final_only','delivery_review'])
def test_new_final_finish_with_visible_candidate_repairs_before_publication(tmp_path,scope):
    from scidiscovery.research_loop import execution
    # Retain the same observer cohort as the delivery fixtures. Merely reading
    # a candidate and rejecting it needs no harness, native process or adapter.
    public=tmp_path/'public';public.mkdir();goal=public/'goal.md'
    goal.write_text('Assess the retained candidate against the original requirements.')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,['never-launched'],max_tokens=10000,max_seconds=120,max_steps=8,
        model='fixture',reasoning_effort='high',search_policy=None,
        history_observer=dict(adapter=str(Path(__file__).resolve().parents[2]/
            'plugins/cov_execution/cov_execution/observer.py'),config=dict(runs='runs',evaluation_key='fixture-public')))
    (root/'runs').mkdir();(root/'runs/model.bin').write_bytes(b'A retained synthetic candidate, never executed.')
    finish(root,1,'H',[],action='experiment')
    script=c.workspace(root,2)/'artifacts/train.py'
    (root/'runs/results.jsonl').write_text(json.dumps(dict(run_id=1,ok=True,val_score=.6,val_acc=.6,
        model_path='/opt/exp/runs/model.bin',script=str(script)))+'\n')
    finish(root,2,'W',[1],files={'train.py':'def train(train_df,val_df): return None\n'})
    assert accepted_budget.read(root)['search']['candidate_count']==1
    if scope=='final_only':
        budget.begin_closeout(root,2,3,'Synthetic protected final assessment',final_only=True)
        job=c.build_job(root,3,'A',[1,2],final_report=dict(source_cutoff=2,stopped_original=None))
    else:job=review(root)
    before=copy.deepcopy(accepted_budget.read(root)['search']['a_recommended'])
    with pytest.raises(OutputRepairRequired) as error:
        publish(root,job,action='finish',candidate='run-1',
            science='The visible candidate still fails the original requirements; decline it.')
    assert error.value.request()['code']=='a_finish_recommendation_inconsistent'
    record=execution.record(root,3)
    assert c.read(record/'science-output.json')['candidate_recommendation']=='run-1'
    assert not (record/'result-identity.json').exists() and not (record/'result.json').exists()
    assert accepted_budget.read(root)['prefix']['cutoff']==2
    assert accepted_budget.read(root)['search']['a_recommended']==before
    assert not budget.closeout_state(root)['actions']


def test_one_gap_requires_request_and_final_reassessment_has_no_second_correction(tmp_path):
    invalid=current_instance(tmp_path/'missing-request');chain(invalid)
    with pytest.raises(OutputRepairRequired,match='decision_request'):
        publish(invalid,review(invalid),action='continue_w')
    root=current_instance(tmp_path/'one-correction');chain(root)
    first=review(root)
    publish(root,first,action='continue_w',request=copy.deepcopy(REQUEST))
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),first,1,2)
    assert route.role=='W' and route.evidence_return==delivery_review.make('delivery_correction',3,1)
    correction=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,evidence_return=route.evidence_return)
    task=c.read(c.workspace(root,4)/'science-task.json')
    assert REQUEST['question'] in str(task) and REQUEST['change_criterion'] in str(task)
    schema=c.result_schema('W',**c.response_options(correction))
    assert schema['properties']['stage_intent']['enum']==['continue','handoff','decision']
    assert schema['properties']['search_plan']==dict(type='null')
    finish(root,4,'W',list(route.parents),text='Corrected the exact validation-object gap.')
    route=controller._route(root,4,'W',handoff_state.read_sealed(root,4),correction,1,2)
    second=c.build_job(root,5,'A',list(route.parents),instruction=route.instruction,evidence_return=route.evidence_return)
    assert delivery_review.binding(second)['corrections_used']==1
    assert 'continue_w' not in c.result_schema('A',**c.response_options(second))['properties']['next_action']['enum']
    with pytest.raises(OutputRepairRequired):
        publish(root,second,action='continue_w',request=copy.deepcopy(REQUEST))


def test_combined_original_criteria_survive_research_return_and_independent_reassessment(tmp_path):
    root=current_instance(tmp_path);chain(root)
    first=review(root)
    request=dict(decision='candidate',
        question='Do the retained comparisons and disputed boundary meet the two original requirements?',
        change_criterion='Use a feasible same-condition comparison for the original relative objective; '
            'reproduce and repair the permitted boundary failure, then verify the original expected output.')
    publish(root,first,action='resume_research',request=request,
        science='Two independent material gaps need reproduction, implementation repair and retesting.')
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),first,1,2)
    assert route.role=='W' and route.evidence_return is None
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction)
    task=c.read(c.workspace(root,4)/'science-task.json')
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert advice['decision_request']==request
    assert advice['conclusion']=='inputs/parents/003/conclusion.json'
    finish(root,4,'W',list(route.parents),stage_intent='decision',
        text='The retained comparison and repaired boundary are reported against the original criteria.')
    route=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,1,2)
    second=c.build_job(root,5,'A',list(route.parents),instruction=route.instruction,evidence_return=route.evidence_return)
    final_task=c.read(c.workspace(root,5)/'science-task.json')
    prior=final_task['assessment_handoff']['reassessment']['previous_a']
    assert prior['step']==3 and prior['next_action']=='resume_research'
    assert prior['decision_request']==request
    for principle in ('close requested criteria', 'eligible original and revised candidates',
            'original primary objectives', 'primary metrics worsen', 'justify the tradeoff'):
        assert principle in final_task['role_contract']
    assert c.read(c.host_record(c.workspace(root,3))/'science-output.json')['decision_request']==request


def test_handoff_cold_route_and_parent_binding_cannot_reset_correction(tmp_path):
    root=current_instance(tmp_path);chain(root)
    first=review(root);publish(root,first,request=copy.deepcopy(REQUEST))
    binding=delivery_review.make('delivery_correction',3,1)
    job=c.build_job(root,4,'W',[1,2,3],evidence_return=binding)
    finish(root,4,'W',[1,2,3],stage_intent='handoff')
    route=controller._route(root,4,'W',handoff_state.read_sealed(root,4),job,1,2)
    controller._save_route(root,4,route,resumed=None)
    saved=controller._saved_route(root,first_step=1,resumed=None,head=accepted_budget.read(root))
    assert saved['route']['evidence_return']==delivery_review.make('delivery_correction',4,1)
    next_job=c.build_job(root,5,'W',list(route.parents),evidence_return=route.evidence_return,instruction=route.instruction)
    assert delivery_review.binding(next_job)['corrections_used']==1
    with pytest.raises(ValueError,match='allowance|scope'):
        c.build_job(root,6,'A',[1,4],evidence_return=delivery_review.make('delivery_review',4,0))
    with pytest.raises(ValueError,match='source'):
        c.build_job(root,7,'A',[1],evidence_return=delivery_review.make('delivery_review',4,1))


def test_ordinary_assessment_cannot_authorize_or_request_finalization(tmp_path):
    root=current_instance(tmp_path);chain(root)
    job=c.build_job(root,3,'A',[1,2])
    original=(root/'jobs/003.json').read_bytes()
    with pytest.raises(OutputRepairRequired):publish(root,job,action='finish')
    assert not (root/'jobs/004.json').exists()
    assert (root/'jobs/003.json').read_bytes()==original


def test_due_supervision_does_not_replace_readiness_or_correction(tmp_path):
    root=current_instance(tmp_path);chain(root)
    worker=c.read_job(root/'jobs/002.json')
    authored=handoff_state.read_sealed(root,2)
    route=controller._route(root,2,'W',authored,worker,1,None)
    selected,request=controller._supervision_route(2,authored,route,facts=facts(),source_job=worker)
    assert selected==route and request is None
    job=review(root)
    assert supervision.worker_review(dict(job,role='W',evidence_return=delivery_review.make('delivery_correction',2,1)),{},
        summary={},budget_fraction=.8,selected_policy=supervision.DEFAULT_POLICY) is None


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_exhausted_original_budget_never_reopens_correction_w(tmp_path,monkeypatch,action):
    root=current_instance(tmp_path);chain(root)
    first=review(root);publish(root,first,action=action,request=copy.deepcopy(REQUEST))
    stamp=budget.clock_stamp()
    later=dict(stamp,at_unix=stamp['at_unix']+10000,at_boottime=stamp['at_boottime']+10000)
    c.write(root/'host-started.json',stamp)
    budget.transition(root,'advance','Fixture consumes original active time')
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(later))
    assert budget.snapshot(root)['seconds_remaining']==0
    calls=[]
    def final_call(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert job['role']=='A' and job['final_only']
        calls.append(step);publish(root,job,action='finish')
    monkeypatch.setattr(controller,'_native_call',final_call)
    result=controller.run(root)
    assert result['status']=='final_a_completed',result
    assert calls and c.read(root/'jobs/004.json')['role']=='A'
    assert not (root/'jobs/005.json').exists()


@pytest.mark.parametrize('seconds,blocked',[(58.6,True),(60.,False),(120.,False)])
def test_fresh_delivery_correction_requires_its_scoped_wall_start_window(tmp_path,monkeypatch,seconds,blocked):
    settings=dict(research_strategy_version=3,wall_deadline=dict(boot_id='fixture',at_boottime=999.))
    limits=dict(seconds_remaining=seconds,max_tokens=1000,wall_deadline_bounded=True)
    monkeypatch.setattr(budget,'snapshot',lambda root,settings:limits)
    monkeypatch.setattr(native,'usage',lambda root:dict(observed_tokens=0))
    binding=delivery_review.make('delivery_correction',3,1)
    reason=controller._launch_limit(tmp_path,settings,role='W',evidence_return=binding)
    assert reason==('delivery_correction_window_unavailable' if blocked else None)
    assert controller._launch_limit(tmp_path,settings,role='W',has_prior_work=True)==(
        'worker_followup_window_unavailable' if blocked else None)
    # Initial work, other roles, and legacy active budgets retain their original
    # launch semantics. Accepted originals bypass this fresh-launch check.
    assert controller._launch_limit(tmp_path,settings,role='W') is None
    assert controller._launch_limit(tmp_path,settings,role='A',evidence_return=binding) is None
    assert controller._launch_limit(tmp_path,settings,role='A',has_prior_work=True) is None
    limits['wall_deadline_bounded']=False
    assert controller._launch_limit(tmp_path,settings,role='W',evidence_return=binding) is None
    assert controller._launch_limit(tmp_path,settings,role='W',has_prior_work=True) is None
    limits['wall_deadline_bounded']=True
    assert controller._launch_limit(tmp_path,dict(settings,research_strategy_version=2),role='W',evidence_return=binding) is None
    assert controller._launch_limit(tmp_path,settings) is None


def test_near_wall_deadline_correction_routes_to_protected_final_before_creating_w(tmp_path,monkeypatch):
    root=current_instance(tmp_path);chain(root)
    first=review(root);publish(root,first,action='continue_w',request=copy.deepcopy(REQUEST))
    snapshot=budget.snapshot
    def remaining(root,settings=None):
        return dict(snapshot(root,settings),seconds_remaining=58.6,wall_deadline_bounded=True)
    calls=[]
    def final_call(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert job['role']=='A' and job['final_only']
        calls.append(step);publish(root,job,action='finish')
    monkeypatch.setattr(budget,'snapshot',remaining)
    monkeypatch.setattr(controller,'_native_call',final_call)
    result=controller.run(root)
    assert result['status']=='final_a_completed',result
    assert calls==[4] and c.read(root/'jobs/004.json')['role']=='A'
    assert not (root/'jobs/005.json').exists()


@pytest.mark.parametrize('entry',['ordinary','resume_research'])
@pytest.mark.parametrize('seconds',[58.6,0.])
def test_cold_worker_followup_preserves_protected_final_before_and_after_deadline(tmp_path,monkeypatch,entry,seconds):
    root=current_instance(tmp_path)
    if entry=='ordinary':
        finish(root,1,'W',[],stage_intent='handoff')
        next_step=2
    else:
        chain(root)
        publish(root,review(root),action='resume_research',request=copy.deepcopy(REQUEST))
        next_step=4
    snapshot=budget.snapshot
    monkeypatch.setattr(budget,'snapshot',lambda root,settings=None:
        dict(snapshot(root,settings),seconds_remaining=seconds,wall_deadline_bounded=True))
    calls=[]
    def final_call(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert job['role']=='A' and job['final_only']
        calls.append(step);publish(root,job,action='finish')
    monkeypatch.setattr(controller,'_native_call',final_call)
    result=controller.run(root)
    assert result['status']=='final_a_completed',result
    assert calls==[next_step] and c.read(root/'jobs'/f'{next_step:03d}.json')['role']=='A'
    assert not (root/'jobs'/f'{next_step+1:03d}.json').exists()
    assert result['reason']=='scientific_delivery_declined'


@pytest.mark.parametrize('accepted',[False,True])
def test_cold_window_retains_initial_worker_and_accepted_original_collection(tmp_path,monkeypatch,accepted):
    root=current_instance(tmp_path)
    if accepted:
        finish(root,1,'W',[],stage_intent='handoff')
        source=c.read_job(root/'jobs/001.json')
        route=controller._route(root,1,'W',handoff_state.read_sealed(root,1),source,None,None)
        job=c.build_job(root,2,'W',list(route.parents),instruction=route.instruction,
            evidence_return=route.evidence_return)
        record=c.host_record(c.workspace(root,2))
        intent=dict(task_ref=c.record_ref(root/'jobs/002.json'))
        c.write(record/'native-intent.json',intent)
        accepted_budget.accept_native(root,2,record,intent)
        # This original was accepted before the remaining window shrank. A
        # recognized interrupted turn is collected without fresh admission.
        monkeypatch.setattr(controller.runtime,'node_state',lambda root,step:'interrupted')
    snapshot=budget.snapshot
    monkeypatch.setattr(budget,'snapshot',lambda root,settings=None:
        dict(snapshot(root,settings),seconds_remaining=58.6,wall_deadline_bounded=True))
    calls=[]
    def execute(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        calls.append((step,job['role'],kwargs.get('launch',False)))
        if job['role']=='W':
            assert not job.get('final_only')
            finish(root,step,'W',[int(ref['path'].split('/')[2]) for ref in job['direct_refs']],
                preserve_native_intent=accepted)
        else:
            publish(root,job,action='finish')
    monkeypatch.setattr(controller,'_native_call',execute)
    result=controller.run(root)
    first=2 if accepted else 1
    assert result['reason']=='scientific_delivery_declined',result
    assert calls==[(first,'W',not accepted),(first+1,'A',True)]
    assert budget.closeout_state(root)['begin'] is None


@pytest.mark.parametrize('seconds,reopens',[(0.,False),(58.6,False),(60.,True)])
def test_raised_final_budget_rechecks_saved_worker_followup_window(tmp_path,monkeypatch,seconds,reopens):
    settings=dict(research_strategy_version=3)
    monkeypatch.setattr(c,'settings',lambda root:settings)
    monkeypatch.setattr(budget,'snapshot',lambda root,settings:
        dict(seconds_remaining=seconds,max_tokens=1000,wall_deadline_bounded=True))
    monkeypatch.setattr(native,'usage',lambda root:dict(observed_tokens=0))
    monkeypatch.setattr(budget,'_events',lambda root:([],None))
    monkeypatch.setattr(budget,'_threshold_raised',lambda events,seq:True)
    monkeypatch.setattr(controller.correction,'gate',lambda root,cutoff:None)
    monkeypatch.setattr(accepted_budget,'read',lambda root:dict(max_local_step=3))
    monkeypatch.setattr(budget,'task_step_available',lambda root,step:True)
    monkeypatch.setattr(budget,'node_admission',lambda *args,**kwargs:None)
    resumed=[]
    monkeypatch.setattr(budget,'resume_final',lambda root,begin,first:resumed.append(first))
    begin=dict(mode='final',seq=1,first_step=3,source_cutoff=2,
        resume_cursor=dict(role='W',evidence_return=None,source_refs=[],author_correction=None))
    assert controller._resume_final(tmp_path,begin) is reopens
    assert resumed==([4] if reopens else [])


@pytest.mark.parametrize('used',[0,1])
def test_resume_research_cold_route_runs_ordinary_w_consultation_and_new_final_a(tmp_path,monkeypatch,used):
    root=current_instance(tmp_path);chain(root)
    goal_id=c.settings(root)['goal_id']
    first=review(root)
    if used:
        publish(root,first,request=copy.deepcopy(REQUEST))
        c.build_job(root,4,'W',[1,2,3],
            evidence_return=delivery_review.make('delivery_correction',3,1))
        finish(root,4,'W',[1,2,3],text='The bounded correction leaves a broader scientific question.')
        first=review(root,step=5,source=4,used=1,parents=[1,4])
    source=first['step'];calls=[];failures=[];save=controller._save_route
    def crash_after_route(root,completed,route,**kwargs):
        save(root,completed,route,**kwargs)
        if completed==source:raise RuntimeError('Fixture crash after durable route')
    def execute_step(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json');calls.append((step,job['role']))
        parents=[int(ref['path'].split('/')[2]) for ref in job['direct_refs']]
        if step==source:
            publish(root,job,action='resume_research',request=copy.deepcopy(REQUEST),
                science='The available evidence warrants returning to ordinary exploration.')
        elif step==source+1:
            assert job['role']=='W' and delivery_review.binding(job) is None
            assert c.settings(root,job)['goal_id']==goal_id and c.guidance.purpose(job)=='research'
            assert {source,first['evidence_return']['step']}<=set(parents)
            assert all(job.get(key)==first.get(key) for key in ('experiment_mode','execution_config_record'))
            task=c.read(c.workspace(root,step)/'science-task.json')
            advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
            assert advice['decision_request']==REQUEST
            assert advice['conclusion']==f'inputs/parents/{source:03d}/conclusion.json'
            schema=c.result_schema('W',**c.response_options(job))
            assert {'revise_h','review','extract'}<=set(schema['properties']['stage_intent']['enum'])
            assert schema['properties'].get('search_plan')!=dict(type='null')
            assert budget.closeout_state(root)['begin'] is None
            assert not (root/'host-delivery/binding.json').exists()
            finish(root,step,'W',parents,stage_intent='revise_h',
                consultation_question='Which alternative representation addresses the original open research question?')
        elif step==source+2:
            assert job['role']=='H' and job.get('purpose')=='worker_consultation'
            finish(root,step,'H',parents,action='wait',text='A different representation may explain the retained counterevidence.')
        elif step==source+3:
            assert job['role']=='W' and delivery_review.binding(job) is None
            finish(root,step,'W',parents,stage_intent='decision',text='The ordinary research now warrants a fresh delivery assessment.')
        else:
            assert step==source+4 and delivery_review.binding(job)==delivery_review.make('delivery_review',source+3,0)
            publish(root,job,action='finish',science='Fresh assessment declines the candidate under the original criteria.')
    def execute(root,step,**kwargs):
        try:
            execute_step(root,step,**kwargs)
        except Exception:
            failures.append(traceback.format_exc())
            raise
    monkeypatch.setattr(controller,'_native_call',execute)
    monkeypatch.setattr(controller,'_save_route',crash_after_route)
    with pytest.raises(RuntimeError,match='Fixture crash'):controller.run(root)
    assert not failures,'\n'.join(failures)
    saved=c.read(root/'host-history/controller-route.json')
    assert saved['route']['role']=='W' and saved['route']['evidence_return'] is None
    original_paths=(root/'settings.json',root/'jobs'/f'{source:03d}.json',
        c.workspace(root,source)/'science-task.json',c.host_record(c.workspace(root,source))/'native-intent.json',
        c.host_record(c.workspace(root,source))/'result-identity.json',
        c.host_record(c.workspace(root,source))/'science-result.schema.json')
    originals={path:path.read_bytes() for path in original_paths}
    consumed=native.usage(root)['observed_tokens']
    monkeypatch.setattr(controller,'_save_route',save)
    result=controller.run(root)
    assert not failures,'\n'.join(failures)
    expected=[(source,'A'),(source+1,'W'),(source+2,'H'),(source+3,'W'),(source+4,'A')]
    assert result['reason']=='scientific_delivery_declined' and calls==expected,result
    assert native.usage(root)['observed_tokens']>consumed
    assert all(path.read_bytes()==data for path,data in originals.items())
    assert controller.run(root)['status']=='finish' and calls==expected


@pytest.mark.process_e2e
@pytest.mark.parametrize('entry',['voluntary','protected'])
def test_real_candidate_final_rejection_has_no_adapter_binding_or_effect(tmp_path,monkeypatch,entry):
    from test_closeout_protocol import scene
    root=scene(tmp_path,[])
    called=[]
    def final_call(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        if entry=='protected':
            assert job['final_only'] and job['delivery_sources']['items']
        else:
            assert delivery_review.scope(job)=='delivery_review' and not job.get('final_only')
        assert 'finish' in c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']
        called.append(step);publish(root,job,action='finish',candidate=None,
            science='Retained candidates use the wrong evaluation object; none is scientifically accepted.')
    monkeypatch.setattr(controller,'_native_call',final_call)
    monkeypatch.setattr(delivery,'prepare_binding',lambda *args: pytest.fail('Rejected candidates cannot bind'))
    monkeypatch.setattr(delivery,'invoke',lambda *args,**kwargs: pytest.fail('Rejected candidates cannot submit'))
    result=(controller.closeout if entry=='protected' else controller.run)(root)
    assert result['reason']=='scientific_delivery_declined' and called==[3]
    assert not budget.closeout_state(root)['actions']
    assert not (root/'submission/model.pkl').exists()
    assert not (root/'host-delivery/binding.json').exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('uncertain',[False,True])
def test_voluntary_ready_one_final_a_delivers_exact_candidate_and_reconciles_original(tmp_path,monkeypatch,uncertain):
    from test_closeout_protocol import scene
    root=scene(tmp_path,[])
    calls=[];effects=[];invoke=delivery.invoke
    entities=[]
    def final_call(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert step==3 and delivery_review.scope(job)=='delivery_review' and not job.get('final_only')
        work=c.workspace(root,step)
        task=c.read(work/'science-task.json')
        entities.extend(task['lineage']['candidates'].get('recent_entities',[]))
        calls.append(step);publish(root,job,action='deliver',candidate='run-1')
    def maybe_unknown(root,intent,remaining,**kwargs):
        effects.append((intent['action_kind'],intent['operation_id']))
        result=invoke(root,intent,remaining,**kwargs)
        if uncertain and intent['action_kind']=='submit':
            assert result['status']=='confirmed'
            return delivery._result(intent['binding'],'unknown','Fixture lost original receipt')
        return result
    monkeypatch.setattr(controller,'_native_call',final_call)
    monkeypatch.setattr(delivery,'invoke',maybe_unknown)
    result=controller.run(root)
    if uncertain:
        assert result['status']=='delivery_unknown'
        result=controller.run(root)
    assert result['status']=='delivery_confirmed',result
    history=c.read(root/'jobs/003.json')['history']
    public=root/history['prefix']['visibility_root']['path']
    index=c.read(public/history['prefix']['tip']['navigation']['path'])
    assert len(entities)==2, (index['entities'],history['view']['candidates'])
    for entity in entities:
        assert c.read(public/entity['page'].removeprefix('inputs/history/'))['observation']['id']==entity['reference']
    assert calls==[3] and not (root/'jobs/004.json').exists()
    actions=budget.closeout_state(root)['actions']
    assert [row['intent']['action_kind'] for row in actions]==['submit','confirm']
    assert all(row['intent']['decision']['step']==3 and row['intent']['binding']['candidate_id']=='run-1' for row in actions)
    assert len({operation for _,operation in effects})==1
    assert [kind for kind,_ in effects]==['submit','confirm']
    assert budget.final_a_barrier(root) is None
    assert controller.run(root)['status']=='delivery_confirmed' and calls==[3]


@pytest.mark.parametrize('changed',[dict(step=1,corrections_used=0),dict(step=2,corrections_used=1)])
def test_input_owner_rejects_changed_scope_before_sealing(tmp_path,changed):
    root=current_instance(tmp_path);chain(root);job=review(root)
    changed_job=dict(job,evidence_return=dict(job['evidence_return'],**changed))
    base=c.settings(root);head=accepted_budget.read(root)
    with pytest.raises(ValueError,match='scope|allowance'):
        c.load_validated_input_facts(root,c.workspace(root,3),changed_job,
            base=base,policy=base,head=head)



def test_controller_runs_one_bounded_correction_and_one_reassessment(tmp_path,monkeypatch):
    root=current_instance(tmp_path);chain(root);calls=[]
    def execute(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json');calls.append((step,job['role']))
        if step==3:
            assert delivery_review.binding(job)['corrections_used']==0
            publish(root,job,request=copy.deepcopy(REQUEST))
        elif step==4:
            assert delivery_review.scope(job)=='delivery_correction'
            assert job['scientific_work_unit']==c.guidance.WORK_UNITS['validate']
            finish(root,step,'W',[int(ref['path'].split('/')[2]) for ref in job['direct_refs']],
                text='The bounded observation corrects the decision-changing validation gap.')
        else:
            assert step==5 and delivery_review.binding(job)['corrections_used']==1
            publish(root,job,action='finish',science='The corrected evidence remains insufficient; decline with limitations.')
    monkeypatch.setattr(controller,'_native_call',execute)
    result=controller.run(root)
    assert result['status']=='finish' and result['reason']=='scientific_delivery_declined',result
    assert calls==[(3,'A'),(4,'W'),(5,'A')] and not (root/'jobs/006.json').exists()
    assert controller.run(root)['status']=='finish' and calls==[(3,'A'),(4,'W'),(5,'A')]


def test_readiness_review_required_share_rule_is_identical_on_resume(tmp_path,monkeypatch):
    job=dict(step=3,role='A',research_strategy_version=3,advisory_scope_version=1)
    target=delivery_review.make('delivery_review',3,0)
    monkeypatch.setattr(role_share,'configured',lambda *args:dict(role_share.DEFAULT))
    monkeypatch.setattr(role_share,'usage',lambda *args:pytest.fail('Required readiness cannot spend optional reflection shares'))
    assert role_share.reason(tmp_path,3,job,dict(next_action='finish'),'A',evidence_return=target) is None
    assert role_share.reason(tmp_path,3,job,dict(next_action='finish'),'A')=='role_repeat_without_evidence'



def test_no_artifact_selected_fork_preserves_consumed_correction_and_validates_parent(tmp_path):
    from scidiscovery.research_loop import fork_runtime, fork_service, fork_sources
    parent=current_instance(tmp_path/'source');chain(parent)
    first=review(parent);publish(parent,first,request=copy.deepcopy(REQUEST))
    correction=c.build_job(parent,4,'W',[1,2,3],
        evidence_return=delivery_review.make('delivery_correction',3,1))
    finish(parent,4,'W',[1,2,3],text='The single bounded correction remains scientifically insufficient.')
    selected=review(parent,step=5,source=4,used=1,parents=[1,4])
    assert not selected['direct_materials']
    with controller._writer(parent):
        pass
    child=tmp_path/'child';allowance=dict(max_tokens=1000,max_seconds=60,max_steps=3)
    preview=fork_service.preview(parent,5,child,budget=allowance)
    assert preview['status']=='fork_preview_ready',preview
    fork_service.create(parent,5,child,budget=allowance,
        expected_preview_id=preview['preview_id'],operation_id='consumed-delivery-correction')
    assert fork_sources.selected_task(child)['job']['evidence_return']==selected['evidence_return']
    admitted=fork_runtime.build_selected_job(child,5)
    assert delivery_review.binding(admitted)==delivery_review.make('delivery_review',4,1)
    assert 'continue_w' not in c.result_schema('A',**c.response_options(admitted))['properties']['next_action']['enum']
    base=c.settings(child);head=accepted_budget.read(child)
    c.load_validated_input_facts(child,c.workspace(child,5),admitted,base=base,policy=base,head=head)
    changed=dict(admitted,evidence_return=delivery_review.make('delivery_review',4,0))
    with pytest.raises(ValueError,match='exact|scope|allowance'):
        c.load_validated_input_facts(child,c.workspace(child,5),changed,base=base,policy=base,head=head)
    assert not (child/'native-evidence/005/native-intent.json').exists()


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_selected_rework_fork_below_window_creates_only_protected_final(tmp_path,monkeypatch,action):
    from scidiscovery.research_loop import fork_service
    parent=gated_instance(tmp_path/'source')
    finish(parent,1,'W',[],stage_intent='decision')
    assessor=review(parent,step=2,source=1,parents=[1])
    publish(parent,assessor,action=action,request=copy.deepcopy(REQUEST))
    route=controller._route(parent,2,'A',handoff_state.read_sealed(parent,2),assessor,None,1)
    c.build_job(parent,3,'W',list(route.parents),instruction=route.instruction,evidence_return=route.evidence_return)
    with controller._writer(parent):
        pass
    child=tmp_path/'child';allowance=dict(max_tokens=1000,max_seconds=60,max_steps=3)
    preview=fork_service.preview(parent,3,child,budget=allowance)
    assert preview['status']=='fork_preview_ready',preview
    fork_service.create(parent,3,child,budget=allowance,
        expected_preview_id=preview['preview_id'],operation_id='rework-window-final-'+action)
    calls=[]
    def conclude(root,step,**kwargs):
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        assert step==3 and job['role']=='A' and job['final_only']
        assert not job.get('fork_source')
        calls.append(step);publish(root,job,action='finish')
    monkeypatch.setattr(controller,'_native_call',conclude)
    (child/'pause.request').unlink()
    result=controller.run(child)
    assert result['reason']=='scientific_delivery_declined',result
    assert calls==[3] and accepted_budget.read(child)['prepared_count']==1
    assert budget.closeout_state(child)['begin']['stop_reason']=='delivery_review_rework_window'
    assert not (child/'jobs/004.json').exists()


@pytest.mark.parametrize('changed',['missing_state','count','lineage','limit','window','missing_owner','false_owner'])
def test_selected_fork_rechecks_delivery_state_and_owner_against_original_policy(tmp_path,changed):
    from scidiscovery.research_loop import fork_runtime, fork_service, fork_sources
    parent=instance(tmp_path/'source',strategy=3,
        delivery_review_policy=dict(rework_enabled=True,worker_delivery_owner=True))
    chain(parent);review(parent)
    with controller._writer(parent):
        pass
    child=tmp_path/'child';allowance=dict(max_tokens=1000,max_seconds=60,max_steps=3)
    preview=fork_service.preview(parent,3,child,budget=allowance)
    assert preview['status']=='fork_preview_ready',preview
    fork_service.create(parent,3,child,budget=allowance,
        expected_preview_id=preview['preview_id'],operation_id='delivery-semantic-'+changed)
    admitted=fork_runtime.build_selected_job(child,3)
    selected=fork_sources.selected_task(child)
    original=selected['job']=copy.deepcopy(selected['job'])
    if changed=='missing_state':original.pop('delivery_review_state')
    elif changed=='count':original['delivery_review_state']['resume_research_used']+=1
    elif changed=='lineage':original['delivery_review_state']['lineage_known']=False
    elif changed=='limit':original['delivery_review_state']['max_resume_research']+=1
    elif changed=='window':original['delivery_review_state']['window']['rework_seconds']+=1
    elif changed=='missing_owner':original.pop('worker_delivery_owner')
    else:original['worker_delivery_owner']=False
    base=c.settings(child);head=accepted_budget.read(child)
    policy=c.settings_for_job(child,admitted,base=base,head=head)
    with pytest.raises(ValueError,match='immutable state|parent lineage|delivery owner'):
        fork_runtime._load_selected_base_facts(child,selected,base=base,policy=policy,head=head)


def test_unavailable_consultation_cursor_uses_inherited_completed_job(tmp_path,monkeypatch):
    from scidiscovery.research_loop import fork_runtime
    source=dict(step=2,role='W')
    payload=dict(role='W',stage_intent='extract')
    saved=dict(completed=2,current_h=None,current_w=2,next_step=4,
        route=dict(role='W',parents=[2],instruction='Retain the exact unavailable-advice return.',
            evidence_return=None,correction_request=None,author_correction=None))
    monkeypatch.setattr(accepted_budget,'unavailable_consultation',lambda *args,**kwargs:dict(route=saved))
    monkeypatch.setattr(fork_runtime,'source_job',lambda root,step:source if step==2 else pytest.fail('Wrong inherited step'))
    monkeypatch.setattr(handoff_state,'read_sealed',lambda root,step:payload)
    cursor=controller._recover_cursor(tmp_path,fork=None,resumed=None,head={},events=[])
    assert cursor.source_job is source and cursor.last is payload
    assert cursor.completed==2 and cursor.first_step==4 and list(cursor.route.parents)==[2]
    assert not (tmp_path/'jobs/002.json').exists()


@pytest.mark.parametrize('rework_enabled',[True,False],ids=['rework-enabled','rework-disabled'])
@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_final_budget_resume_populates_continuation_and_delivery_context_across_skipped_step(
        tmp_path,rework_enabled,action):
    from unittest.mock import patch
    from scidiscovery.research_loop import continuation, execution
    root=instance(tmp_path,strategy=3,delivery_review_policy=dict(rework_enabled=rework_enabled))
    memory=dict(
        question='Does the candidate artifact satisfy the validation check?',
        candidates=[dict(
            candidate='artifacts/model.bin',
            data='public split',
            evaluation='validation check',
            evidence=[],
            failure_condition='none observed yet',
            open_question='Check the single validation gap',
            limitations=['Public split only'],
        )],
    )
    write=c.write
    def authored_w(path,value):
        if path.name=='science-output.json':
            value=dict(value,research_memory=copy.deepcopy(memory))
        return write(path,value)
    with patch.object(c,'write',authored_w):
        finish(root,1,'W',[],stage_intent='decision',
            files={'model.bin':'candidate bytes\n'},
            text='Trained candidate artifacts/model.bin on the public split.')
    assessor=review(root,step=2,source=1,parents=[1])
    request=dict(decision='candidate',
        question='Does artifacts/model.bin pass the validation check?',
        change_criterion='Validation result on artifacts/model.bin decides delivery.')
    publish(root,assessor,action=action,request=copy.deepcopy(request),
        science='One bounded validation check is needed before delivery.')
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,
        'delivery_review_rework_window' if rework_enabled else 'wall_limit',
        final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    assert budget.normal_resume(root)['first_step']==4
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['normal_resume'] is not None
    if rework_enabled:
        state=worker['delivery_review_state']
        assert state['version']==2 and state['lineage_known'] is True
        assert state['resume_research_used']==int(action=='resume_research')
        assert state['rework_window_seconds']==assessor['delivery_review_state']['window']['rework_seconds']
    else:
        assert 'delivery_review_state' not in worker
    assert worker['worker_continuation']['requester_step']==1
    assert worker['worker_continuation']['advice_step']==2
    task=c.read(c.workspace(root,4)/'science-task.json')
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert advice['conclusion']=='inputs/parents/002/conclusion.json'
    assert advice['decision_request']==request and advice['next_action']==action
    if action=='continue_w':
        expected_subject=dict(path='inputs/parents/001/artifacts/model.bin',size_bytes=len(b'candidate bytes\n'))
        assert worker['delivery_context']==dict(version=1,subject=expected_subject)
        assert advice['correction_subject']==expected_subject
    else:
        assert 'delivery_context' not in worker
        assert 'correction_subject' not in advice
    c._validate_inputs(root,c.workspace(root,4),worker)
    class _Backend:
        name='fixture'
        def recovery_capability(self,kind):
            return dict(status='unsupported')
    launch=continuation.consultation_launch(root,worker,settings=c.settings(root,worker),
        backend=_Backend(),profile=worker.get('native_profile'))
    assert launch['context_mode']=='new_context'
    assert launch['worker_continuation']['requester_step']==1
    assert launch['worker_continuation']['advice_step']==2


def test_final_budget_resume_preserves_consultation_continuation_and_lineage_across_skipped_step(tmp_path):
    from scidiscovery.research_loop import continuation, execution
    root=gated_instance(tmp_path)
    finish(root,1,'W',[],stage_intent='revise_h',
        consultation_question='Which alternative representation addresses the retained counterevidence?')
    w1=c.read_job(root/'jobs/001.json')
    h_route=controller._route(root,1,'W',handoff_state.read_sealed(root,1),w1,None,None)
    h_job=c.build_job(root,2,h_route.role,list(h_route.parents),instruction=h_route.instruction,
        evidence_return=h_route.evidence_return)
    finish(root,2,'H',list(h_route.parents),action='wait',
        text='A different representation may explain the retained counterevidence.')
    route=controller._route(root,2,'H',handoff_state.read_sealed(root,2),h_job,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,'wall_limit',final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained consultation return.')
    assert controller._resume_final(root,begin)
    assert budget.normal_resume(root)['first_step']==4
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    state=worker['delivery_review_state']
    assert state['version']==2 and state['lineage_known'] is True
    assert 'rework_window_seconds' not in state
    assert worker['worker_continuation']['requester_step']==1
    assert worker['worker_continuation']['advice_step']==2
    task=c.read(c.workspace(root,4)/'science-task.json')
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert advice['conclusion']=='inputs/parents/002/conclusion.json'
    c._validate_inputs(root,c.workspace(root,4),worker)
    class _Backend:
        name='fixture'
        def recovery_capability(self,kind):
            return dict(status='unsupported')
    launch=continuation.consultation_launch(root,worker,settings=c.settings(root,worker),
        backend=_Backend(),profile=worker.get('native_profile'))
    assert launch['context_mode']=='new_context'
    assert launch['worker_continuation']['requester_step']==1
    assert launch['worker_continuation']['advice_step']==2


def test_pre_patch_frozen_normal_resume_without_rework_policy_replays_cleanly(tmp_path):
    from scidiscovery.research_loop import accepted_prefix, execution
    root=instance(tmp_path,strategy=3,delivery_review_policy=dict(rework_enabled=False))
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action='continue_w',request=copy.deepcopy(REQUEST))
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,'wall_limit',final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore exact retained research return.')
    assert controller._resume_final(root,begin)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['worker_continuity_version']==3
    # Simulate an already-frozen pre-patch v2 original with no worker_continuation/delivery_context.
    legacy=copy.deepcopy(worker)
    legacy['worker_continuity_version']=2
    legacy.pop('worker_continuation',None)
    legacy.pop('delivery_context',None)
    facts=c.load_validated_input_facts(root,c.workspace(root,4),worker,base=c.settings(root),
        policy=c.settings(root,worker),head=accepted_budget.read(root))
    task_path=c.workspace(root,4)/'science-task.json'
    task=c.read(task_path)
    ref=next(row for row in legacy['direct_refs'] if row['path']=='inputs/parents/002/conclusion.json')
    _,public=c._parent_public(legacy,ref,source=facts['sources'][2])
    legacy_view=c._parent_view(legacy,ref,source=dict(facts=facts['sources'][2],public=public,
        member=accepted_prefix.member(root,legacy['history']['prefix'],2)))
    assert 'relation' not in legacy_view and 'decision_request' not in legacy_view
    task['parents']=[legacy_view if row['conclusion']==ref['path'] else row for row in task['parents']]
    c.write(root/'jobs/004.json',c.job_record(legacy))
    c.write(task_path,task)
    c._validate_inputs(root,c.workspace(root,4),legacy)
    assert c.job_record(c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return))==c.job_record(legacy)


def test_fork_selected_post_normal_resume_consultation_retains_v2_state_and_continuation(tmp_path):
    from scidiscovery.research_loop import continuation, execution, fork_runtime, fork_service
    parent=gated_instance(tmp_path/'source')
    finish(parent,1,'W',[],stage_intent='revise_h',
        consultation_question='Which mechanism hypothesis resolves the retained discrepancy?')
    w1=c.read_job(parent/'jobs/001.json')
    h_route=controller._route(parent,1,'W',handoff_state.read_sealed(parent,1),w1,None,None)
    h_job=c.build_job(parent,2,h_route.role,list(h_route.parents),instruction=h_route.instruction,
        evidence_return=h_route.evidence_return)
    finish(parent,2,'H',list(h_route.parents),action='wait',
        text='Test the alternative coupling mechanism.')
    route=controller._route(parent,2,'H',handoff_state.read_sealed(parent,2),h_job,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(parent,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(parent,2,3,'wall_limit',final_only=True,resume_cursor=cursor)
    budget.amend(parent,max_seconds=7200,authorization_note='Restore exact retained consultation return.')
    assert controller._resume_final(parent,begin)
    c.build_job(parent,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    with controller._writer(parent):
        pass
    child=tmp_path/'child';allowance=dict(max_tokens=1000,max_seconds=3600,max_steps=4)
    preview=fork_service.preview(parent,4,child,budget=allowance)
    assert preview['status']=='fork_preview_ready',preview
    fork_service.create(parent,4,child,budget=allowance,
        expected_preview_id=preview['preview_id'],operation_id='fork-normal-resume-gap')
    admitted=fork_runtime.build_selected_job(child,4)
    assert 'normal_resume' not in admitted
    assert admitted['worker_continuity_version']==3
    assert admitted['delivery_review_state']['version']==2 and admitted['delivery_review_state']['lineage_known'] is True
    assert admitted['worker_continuation']['requester_step']==1 and admitted['worker_continuation']['advice_step']==2
    class _Backend:
        name='fixture'
        def recovery_capability(self,kind):
            return dict(status='unsupported')
    launch=continuation.consultation_launch(child,admitted,settings=c.settings(child,admitted),
        backend=_Backend(),profile=admitted.get('native_profile'))
    assert launch['worker_continuation']['requester_step']==1
    assert launch['worker_continuation']['advice_step']==2


def test_resumed_gap_delivery_correction_renders_retained_evidence_only_for_cold_and_resumed_turns(tmp_path):
    from scidiscovery.research_loop import execution
    root=gated_instance(tmp_path)
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action='continue_w',request=copy.deepcopy(REQUEST))
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,'delivery_review_rework_window',final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['worker_continuity_version']==3
    assert delivery_review.scope(worker)=='delivery_correction'
    assert not ((worker.get('search') or {}).get('breadth') or {}).get('mechanisms',[])
    task=c.read(c.workspace(root,4)/'science-task.json')
    requester=c.read_job(root/'jobs/001.json')
    interface=dict(executor='local_execution:command',capabilities=dict(query=True),
        result_protocol='local_result.v1')
    cold_intent=dict(context_mode='new_context',
        worker_continuation=dict(version=1,requester_step=1,advice_step=2,
            mode='new_context',fallback_reason='consultation_resume_unsupported_backend'))
    cold_prompt,_,_=native.render_scientific_request(worker,task,cold_intent,
        backend_name='codex',instruction_transport='developer',
        execution_interface=interface,managed_command=['exp'],
        resume_session_accepted=False)
    assert 'Use retained evidence only' in cold_prompt
    assert 'using the frozen number' not in cold_prompt
    resumed_intent=dict(context_mode='same_context',session=dict(thread_id='fixture-thread'),
        worker_continuation=dict(version=1,requester_step=1,advice_step=2,
            mode='resume_requested',fallback_reason=None))
    resumed_prompt,_,_=native.render_scientific_request(worker,task,resumed_intent,
        backend_name='codex',instruction_transport='developer',
        execution_interface=interface,managed_command=['exp'],
        resume_session_accepted=True,requester_job=requester)
    assert 'Use retained evidence only' in resumed_prompt
    assert 'using the frozen number' not in resumed_prompt


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_pre_patch_5152427e_v2_gap_state_without_continuation_replays_cleanly(tmp_path,action):
    from scidiscovery.research_loop import accepted_prefix, execution
    root=gated_instance(tmp_path)
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action=action,request=copy.deepcopy(REQUEST))
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,'delivery_review_rework_window',final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['worker_continuity_version']==3
    assert worker['delivery_review_state']['version']==2
    # Simulate an already-frozen pre-patch 5152427e original: v2 delivery_review_state,
    # worker_continuity_version==2, no worker_continuation, with consultation_advice in science-task.json.
    legacy=copy.deepcopy(worker)
    legacy['worker_continuity_version']=2
    legacy.pop('worker_continuation',None)
    legacy.pop('delivery_context',None)
    c.write(root/'jobs/004.json',c.job_record(legacy))
    task=c.read(c.workspace(root,4)/'science-task.json')
    advice=next(row for row in task['parents'] if row.get('relation')=='consultation_advice')
    assert advice['conclusion']=='inputs/parents/002/conclusion.json'
    assert advice['decision_request']==REQUEST and advice['next_action']==action
    facts=c.load_validated_input_facts(root,c.workspace(root,4),legacy,base=c.settings(root),
        policy=c.settings(root,legacy),head=accepted_budget.read(root))
    ref=next(row for row in legacy['direct_refs'] if row['path']=='inputs/parents/002/conclusion.json')
    _,public=c._parent_public(legacy,ref,source=facts['sources'][2])
    view=c._parent_view(legacy,ref,source=dict(facts=facts['sources'][2],public=public,
        member=accepted_prefix.member(root,legacy['history']['prefix'],2)),
        limitation_bytes=1024//max(1,len(legacy['direct_refs'])))
    assert view==advice
    c._validate_inputs(root,c.workspace(root,4),legacy)
    assert c.job_record(c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return))==c.job_record(legacy)


@pytest.mark.parametrize('rework_enabled',[True,False],ids=['rework-enabled','rework-disabled'])
@pytest.mark.parametrize('action',['resume_research','continue_w'])
def test_next_delivery_review_after_post_normal_resume_w_keeps_reassessment_and_phase(
        tmp_path,rework_enabled,action):
    from scidiscovery.research_loop import execution
    root=instance(tmp_path,strategy=3,delivery_review_policy=dict(rework_enabled=rework_enabled))
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action=action,request=copy.deepcopy(REQUEST),
        science='Material gap needs targeted verification before delivery.')
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,
        'delivery_review_rework_window' if rework_enabled else 'wall_limit',
        final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['worker_continuity_version']==3
    finish(root,4,'W',list(route.parents),stage_intent='decision',
        text='Addressed the requested verification check against the original criterion.')
    following=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,None,1)
    final=c.build_job(root,5,'A',list(following.parents),instruction=following.instruction,
        evidence_return=following.evidence_return)
    assert final['assessment_handoff_version']==5
    reassessment=final['assessment_handoff']['reassessment']
    assert reassessment['previous_a']['step']==2
    assert reassessment['previous_a']['next_action']==action
    assert reassessment['previous_a']['decision_request']==REQUEST
    assert c._load_delivery_review_phase(root,final,base=c.settings(root),sources={},members={})=='reassessment'
    without_handoff={key:value for key,value in final.items() if key!='assessment_handoff'}
    assert c._load_delivery_review_phase(root,without_handoff,base=c.settings(root),sources={},members={})=='reassessment'
    assert 'close requested criteria' in final['role_purpose_instruction']
    assert 'original primary objectives' in final['role_purpose_instruction']
    final_task=c.read(c.workspace(root,5)/'science-task.json')
    assert final_task['role_contract']==final['role_purpose_instruction']
    assert final_task['assessment_handoff']['reassessment']['previous_a']['step']==2
    c._validate_inputs(root,c.workspace(root,5),final)
    c.load_validated_input_facts(root,c.workspace(root,5),final,base=c.settings(root),
        policy=c.settings(root,final),head=accepted_budget.read(root))


@pytest.mark.parametrize('mode',['5152427e','94fbd341_gated','94fbd341_ungated'])
@pytest.mark.parametrize('action',['resume_research','continue_w'])
def test_frozen_v4_assessment_handoff_replays_cleanly_across_skipped_final_gap(tmp_path,mode,action):
    from scidiscovery.research_loop import execution
    rework_enabled=(mode!='94fbd341_ungated')
    root=instance(tmp_path,strategy=3,delivery_review_policy=dict(rework_enabled=rework_enabled))
    finish(root,1,'W',[],stage_intent='decision')
    assessor=review(root,step=2,source=1,parents=[1])
    publish(root,assessor,action=action,request=copy.deepcopy(REQUEST),
        science='Material gap needs targeted verification before delivery.')
    route=controller._route(root,2,'A',handoff_state.read_sealed(root,2),assessor,None,1)
    cursor=controller._route_payload(route)
    cursor['source_refs']=[dict(step=number,seal_ref=c.record_ref(execution.origin(root,number)/'result-identity.json'))
        for number in (1,2)]
    begin=budget.begin_closeout(root,2,3,
        'delivery_review_rework_window' if rework_enabled else 'wall_limit',
        final_only=True,resume_cursor=cursor)
    budget.amend(root,max_seconds=7200,authorization_note='Restore the exact retained research return.')
    assert controller._resume_final(root,begin)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    assert worker['worker_continuity_version']==3
    if mode=='5152427e':
        assert worker['delivery_review_state']['version']==2
        legacy_w4=copy.deepcopy(worker)
        legacy_w4['worker_continuity_version']=2
        legacy_w4.pop('worker_continuation',None)
        legacy_w4.pop('delivery_context',None)
        c.write(root/'jobs/004.json',c.job_record(legacy_w4))
        worker=legacy_w4
    finish(root,4,'W',list(route.parents),stage_intent='decision',
        text='Addressed the requested verification check against the original criterion.')
    sealed_w4=c.read_job(root/'jobs/004.json')
    if mode=='5152427e':
        assert sealed_w4['worker_continuity_version']==2
        assert sealed_w4['delivery_review_state']['version']==2
        assert 'worker_continuation' not in sealed_w4
    else:
        assert sealed_w4['worker_continuity_version']==3

    # Newly built v5 A5 traverses the skipped FINAL3 gap and validates cleanly.
    route5=controller._route(root,4,'W',handoff_state.read_sealed(root,4),sealed_w4,None,1)
    a5_v5=c.build_job(root,5,'A',list(route5.parents),instruction=route5.instruction,
        evidence_return=route5.evidence_return)
    base=c.settings(root)
    head5=accepted_budget.read(root)
    assert a5_v5['assessment_handoff_version']==5
    assert a5_v5['assessment_handoff']['reassessment']['previous_a']['step']==2
    assert a5_v5['assessment_handoff']['reassessment']['previous_a']['next_action']==action
    c.load_validated_input_facts(root,c.workspace(root,5),a5_v5,base=base,
        policy=c.settings(root,a5_v5),head=head5)

    # Frozen v4 A5 recorded before v5 has no reassessment across the gap and must replay cleanly.
    frozen_v4_a5=copy.deepcopy(a5_v5)
    frozen_v4_a5['assessment_handoff_version']=4
    frozen_v4_a5['assessment_handoff']=dict(current_w='inputs/parents/004/conclusion.json')
    task5_path=c.workspace(root,5)/'science-task.json'
    task5=c.read(task5_path)
    task5['assessment_handoff']=copy.deepcopy(frozen_v4_a5['assessment_handoff'])
    c.write(root/'jobs/005.json',c.job_record(frozen_v4_a5))
    c.write(task5_path,task5)
    c.load_validated_input_facts(root,c.workspace(root,5),frozen_v4_a5,base=base,
        policy=c.settings(root,frozen_v4_a5),head=head5)
    c._validate_inputs(root,c.workspace(root,5),frozen_v4_a5)
    assert c.job_record(c.build_job(root,5,'A',list(route5.parents),instruction=route5.instruction,
        evidence_return=route5.evidence_return))==c.job_record(frozen_v4_a5)
    with pytest.raises(ValueError,match='W/H decision lineage'):
        c.load_validated_input_facts(root,c.workspace(root,5),dict(frozen_v4_a5,assessment_handoff_version=5),
            base=base,policy=c.settings(root,frozen_v4_a5),head=head5)

    # Multi-round continuation: A5 -> resume_research -> W6 -> A7.
    publish(root,frozen_v4_a5,action='resume_research',request=copy.deepcopy(REQUEST),
        science='Second-round check needs follow-up verification before delivery.')
    route6=controller._route(root,5,'A',handoff_state.read_sealed(root,5),frozen_v4_a5,None,4)
    w6=c.build_job(root,6,'W',list(route6.parents),instruction=route6.instruction,
        evidence_return=route6.evidence_return)
    finish(root,6,'W',list(route6.parents),stage_intent='decision',
        text='Completed second-round verification check against the original criterion.')
    route7=controller._route(root,6,'W',handoff_state.read_sealed(root,6),w6,None,4)
    a7_v5=c.build_job(root,7,'A',list(route7.parents),instruction=route7.instruction,
        evidence_return=route7.evidence_return)
    head7=accepted_budget.read(root)
    assert a7_v5['assessment_handoff_version']==5
    reassessment7=a7_v5['assessment_handoff']['reassessment']
    assert reassessment7['previous_a']['step']==5
    assert [row['step'] for row in reassessment7['prior_assessments']]==[2]
    assert reassessment7['prior_assessments_omitted_count']==0
    c.load_validated_input_facts(root,c.workspace(root,7),a7_v5,base=base,
        policy=c.settings(root,a7_v5),head=head7)

    # Frozen v4 A7 omits A2 from prior_assessments across the skipped FINAL3 gap and replays cleanly.
    frozen_v4_a7=copy.deepcopy(a7_v5)
    frozen_v4_a7['assessment_handoff_version']=4
    frozen_v4_a7['assessment_handoff']['reassessment'].pop('prior_assessments')
    frozen_v4_a7['assessment_handoff']['reassessment'].pop('prior_assessments_omitted_count')
    task7_path=c.workspace(root,7)/'science-task.json'
    task7=c.read(task7_path)
    task7['assessment_handoff']=copy.deepcopy(frozen_v4_a7['assessment_handoff'])
    c.write(root/'jobs/007.json',c.job_record(frozen_v4_a7))
    c.write(task7_path,task7)
    c.load_validated_input_facts(root,c.workspace(root,7),frozen_v4_a7,base=base,
        policy=c.settings(root,frozen_v4_a7),head=head7)
    c._validate_inputs(root,c.workspace(root,7),frozen_v4_a7)
    assert c.job_record(c.build_job(root,7,'A',list(route7.parents),instruction=route7.instruction,
        evidence_return=route7.evidence_return))==c.job_record(frozen_v4_a7)
    with pytest.raises(ValueError,match='W/H decision lineage'):
        c.load_validated_input_facts(root,c.workspace(root,7),dict(frozen_v4_a7,assessment_handoff_version=5),
            base=base,policy=c.settings(root,frozen_v4_a7),head=head7)


@pytest.mark.parametrize('invalid',[True,False,0,3.0,4,'3',None])
def test_require_job_format_validates_worker_continuity_version_strictly(invalid):
    from scidiscovery.research_loop import continuation, protocol
    base=dict(handoff_protocol=protocol.CURRENT,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,lineage_projection_version=1)
    assert protocol.require_job_format(base)==base
    for valid in (1,2,3):
        job=dict(base,worker_continuity_version=valid)
        assert protocol.require_job_format(job)==job
    with pytest.raises(protocol.UnsupportedProtocol,match='continuity version'):
        protocol.require_job_format(dict(base,worker_continuity_version=invalid))
    gap_job=dict(step=4,role='W',worker_continuity_version=invalid,
        direct_refs=[dict(path='inputs/parents/001/conclusion.json')])
    assert continuation.advice_parent_step(gap_job)==3
    if invalid in (True,3.0,'3'):
        selected=delivery_review.policy(dict(rework_enabled=True))
        source_h=dict(step=1,role='H',research_strategy_version=3,direct_refs=[])
        source_h['delivery_review_state']=delivery_review.freeze_state(
            source_h,sources={},selected=selected,limits=None)
        state=delivery_review.freeze_state(gap_job,
            sources={1:dict(job=source_h,payload=dict(next_action='wait'))},
            selected=selected,limits=None)
        assert state['version']==1 and state['lineage_known'] is False


def test_continuity_predicates_single_source_of_truth():
    from scidiscovery.research_loop import continuation
    gap_refs=[dict(path='inputs/parents/001/conclusion.json'),dict(path='inputs/parents/002/conclusion.json')]
    correction=delivery_review.make('delivery_correction',2,1)
    def w_job(**extra):
        return dict(step=4,role='W',research_strategy_version=3,direct_refs=gap_refs,**extra)

    omitted=w_job()
    assert continuation.continuity_version(omitted) is None
    assert continuation.valid_continuity_version(omitted) is True
    assert continuation.supports_consultation_continuity(omitted) is False
    assert continuation.supports_delivery_advice(omitted) is False
    assert continuation.is_gap_resumed(omitted) is False
    assert continuation.is_gap_resumed(dict(omitted,normal_resume=dict(seq=1))) is True
    assert continuation.direct_parent_step(omitted)==3
    assert continuation.advice_parent_step(omitted)==3
    assert continuation.is_first_delivery_correction(
        dict(omitted,evidence_return=correction),same_context=False,continuation_active=False) is False

    v1=w_job(worker_continuity_version=1)
    assert continuation.continuity_version(v1)==1
    assert continuation.valid_continuity_version(v1) is True
    assert continuation.supports_consultation_continuity(v1) is True
    assert continuation.supports_delivery_advice(v1) is False
    assert continuation.is_gap_resumed(v1) is False
    assert continuation.is_gap_resumed(dict(v1,normal_resume=dict(seq=1))) is True
    assert continuation.direct_parent_step(v1)==3
    assert continuation.advice_parent_step(v1)==3
    assert continuation.is_first_delivery_correction(
        dict(v1,evidence_return=correction),same_context=False,continuation_active=False) is False
    assert continuation.is_first_delivery_correction(
        dict(v1,evidence_return=correction),same_context=True,continuation_active=True) is False

    v2_plain=w_job(worker_continuity_version=2)
    assert continuation.continuity_version(v2_plain)==2
    assert continuation.valid_continuity_version(v2_plain) is True
    assert continuation.supports_consultation_continuity(v2_plain) is True
    assert continuation.supports_delivery_advice(v2_plain) is True
    assert continuation.is_gap_resumed(v2_plain) is False
    assert continuation.is_gap_resumed(dict(v2_plain,normal_resume=dict(seq=1))) is True
    assert continuation.direct_parent_step(v2_plain)==3
    assert continuation.advice_parent_step(v2_plain)==3
    assert continuation.direct_parent_step(dict(v2_plain,delivery_review_state=dict(version=1)))==3
    assert continuation.advice_parent_step(dict(v2_plain,delivery_review_state=dict(version=1)))==3
    v2_corr=dict(v2_plain,evidence_return=correction)
    assert continuation.is_first_delivery_correction(v2_corr,same_context=False,continuation_active=False) is True
    assert continuation.is_first_delivery_correction(v2_corr,same_context=True,continuation_active=True) is True
    assert continuation.is_first_delivery_correction(v2_corr,same_context=True,continuation_active=False) is False
    assert continuation.is_first_delivery_correction(v2_plain,same_context=False,continuation_active=False) is False
    assert continuation.is_first_delivery_correction(
        dict(v2_plain,role='A',evidence_return=delivery_review.make('delivery_review',2,0)),
        same_context=False,continuation_active=False) is False

    # Pre-patch v2 job with v2 delivery_review_state resolves gap lineage/parent view
    # without retroactively attaching worker_continuation advice.
    v2_state_v2=w_job(worker_continuity_version=2,delivery_review_state=dict(version=2))
    assert continuation.supports_delivery_advice(v2_state_v2) is True
    assert continuation.is_gap_resumed(v2_state_v2) is False
    assert continuation.direct_parent_step(v2_state_v2)==2
    assert continuation.direct_parent_step(v2_state_v2,for_continuation=True)==3
    assert continuation.advice_parent_step(v2_state_v2)==3

    # Post-patch v3 gap jobs agree across absent state, v2 state, frozen v1 state, and empty refs.
    v3_plain=w_job(worker_continuity_version=3)
    assert continuation.continuity_version(v3_plain)==3
    assert continuation.valid_continuity_version(v3_plain) is True
    assert continuation.supports_consultation_continuity(v3_plain) is True
    assert continuation.supports_delivery_advice(v3_plain) is True
    assert continuation.is_gap_resumed(v3_plain) is True
    assert continuation.direct_parent_step(v3_plain)==2
    assert continuation.advice_parent_step(v3_plain)==2
    v3_state_v2=dict(v3_plain,delivery_review_state=dict(version=2))
    assert continuation.direct_parent_step(v3_state_v2)==2
    assert continuation.advice_parent_step(v3_state_v2)==2
    v3_state_v1=dict(v3_plain,delivery_review_state=dict(version=1))
    assert continuation.direct_parent_step(v3_state_v1)==3
    assert continuation.advice_parent_step(v3_state_v1)==3
    assert continuation.direct_parent_step(dict(v3_plain,direct_refs=[]))==3
    assert continuation.advice_parent_step(dict(v3_plain,direct_refs=[]))==3
    v3_corr=dict(v3_plain,evidence_return=correction)
    assert continuation.is_first_delivery_correction(v3_corr,same_context=False,continuation_active=False) is True
    assert continuation.is_first_delivery_correction(v3_corr,same_context=True,continuation_active=True) is True
    assert continuation.is_first_delivery_correction(v3_corr,same_context=True,continuation_active=False) is False

    # Invalid non-int and out-of-range versions are strictly rejected without bool/float coercion.
    for invalid in (True,False,0,1.0,2.0,3.0,4,'1','2','3',None):
        bad=w_job(worker_continuity_version=invalid)
        assert continuation.continuity_version(bad) is None
        assert continuation.valid_continuity_version(bad) is False
        assert continuation.supports_consultation_continuity(bad) is False
        assert continuation.supports_delivery_advice(bad) is False
        assert continuation.is_gap_resumed(bad) is False
        assert continuation.is_gap_resumed(dict(bad,normal_resume=dict(seq=1))) is True
        assert continuation.direct_parent_step(bad)==3
        assert continuation.advice_parent_step(bad)==3
        bad_corr=dict(bad,evidence_return=correction)
        assert continuation.is_first_delivery_correction(bad_corr,same_context=False,continuation_active=False) is False
        assert continuation.is_first_delivery_correction(bad_corr,same_context=True,continuation_active=True) is False

    # Non-dict delivery_review_state or non-int version (float/bool/str) must never enable gap traversal.
    for bad_state in ('v2',2,[2],dict(version=2.0),dict(version='2'),dict(version=True),dict(version=None)):
        assert continuation.direct_parent_step(w_job(worker_continuity_version=2,delivery_review_state=bad_state))==3
        assert continuation.direct_parent_step(w_job(worker_continuity_version=3,delivery_review_state=bad_state))==3
        assert continuation.advice_parent_step(w_job(worker_continuity_version=3,delivery_review_state=bad_state))==3
