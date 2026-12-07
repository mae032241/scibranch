"""Current readiness/refusal contracts; fixtures never invoke a model or solver."""
import copy
import base64
import json
from pathlib import Path
import traceback
import zlib

import pytest

from scidiscovery.research_loop import (
    accepted_budget, accepted_prefix, budget, contracts as c, controller, delivery, delivery_review, guidance,
    handoff_state, native, role_share, supervision,
)
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_decision_contract import REQUEST
from test_direction_supervision_routing import facts
from test_history_handoff import finish
from test_worker_led_strategy import instance, publish, chain
from execution_fixtures import execution_registry, remote_registry


@pytest.mark.process_e2e
def test_default_notice_and_review_resume_admit_new_managed_work_without_automatic_a(tmp_path,monkeypatch,remote_registry):
    """Synthetic adapter originals exercise real admission; no model or scientific qualification."""
    from test_adaptive_a_budget import _publish_synthetic
    from test_nonlocal_execution_observation import case, research
    from scidiscovery.research_loop import execution, experiments as e, search
    root,worker,config,_=case(tmp_path,monkeypatch)
    selected=c.settings(root)
    assert selected['search_policy'] is not None
    assert selected['supervision_policy']==supervision.policy()
    assert selected['supervision_policy']['mode']=='notice'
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
    assert not supervision.due(facts['summary'],budget_facts=facts['budget_facts'])['automatic_allowed']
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
    # New evidence retains its frontier without forcing another A; the
    # accepted assessment did not reset any global budget.
    _publish_synthetic(root,resumed,tokens=1100,intent=fresh_intent)
    c.seal_result(root,4)
    later=controller._supervision_facts(root,selected)
    due=supervision.due(later['summary'],budget_facts=later['budget_facts'])
    assert due['fresh_input'] and not due['automatic_allowed']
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


@pytest.mark.parametrize('remaining,total,resume_closed,correction_closed',[
    (239.,3600.,True,True),(240.,3600.,True,False),(300.,3600.,True,False),
    (599.,3600.,True,False),(600.,3600.,False,False),
    (499.,10000.,True,True),(500.,10000.,True,False),
    (999.,10000.,True,False),(1000.,10000.,False,False)])
def test_frozen_rework_windows_are_action_specific_and_replay_without_clock_read(
        tmp_path,monkeypatch,remaining,total,resume_closed,correction_closed):
    from scidiscovery.research_loop import decision, budget_notice
    root=gated_instance(tmp_path);chain(root)
    snapshot=budget._snapshot
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=remaining,max_seconds=total))
    job=review(root)
    window=job['delivery_review_state']['window']
    assert window==dict(seconds_remaining=remaining,total_seconds=total,rework_seconds=max(600.,.10*total))
    choices=c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']
    assert choices==(['deliver','finish']+([] if resume_closed else ['resume_research'])
        +([] if correction_closed else ['continue_w']))
    assert job['role_purpose_instruction'].count(c.guidance.DELIVERY_CANDIDATE_COMPARISON)==1
    notice=budget_notice.closeout_notice(job,{},dimension='time',target_reached=False,
        shared_reached=False,delivery_rework_closed=correction_closed,delivery_resume_closed=resume_closed)
    if correction_closed:
        assert notice['text'].startswith('Rework window closed. A: finish independent probes')
        assert 'Time budget risk' not in notice['text'] and 'Stop new probes' not in notice['text']
        assert 'continue_w' not in notice['text'] and 'resume_research' not in notice['text']
        assert len(notice['text'].encode('utf-8'))<=budget_notice.MAX_NOTICE_BYTES
    elif resume_closed:
        assert 'continue_w for one bounded check' in notice['text']
        assert 'resume_research window closed' in notice['text']
        assert 'Full resume_research is closed' in c.response_instructions(job)['delivery_selection']
        contract = c.read(c.workspace(root,3)/'science-task.json')['role_contract']
        assert contract == job['role_purpose_instruction']
        assert 'Full resume_research is closed' in contract
        assert 'Use continue_w only' in contract
        assert 'use resume_research when' not in contract and 'under resume_research' not in contract
    else:
        assert notice is None
    raw=(root/'jobs/003.json').read_bytes()
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:pytest.fail('Frozen job replay must not resample time'))
    assert review(root)==job and (root/'jobs/003.json').read_bytes()==raw
    for action,closed in (('continue_w',correction_closed),('resume_research',resume_closed)):
        payload=dict(next_action=action,decision_request=REQUEST,scientific_result='A retained gap.')
        if closed:
            message='deliver or finish' if correction_closed else 'resume_research is closed'
            with pytest.raises(OutputRepairRequired,match=message):
                decision.require_request(job,payload)
            with pytest.raises(ValueError,match='rework is closed'):
                controller._route(root,3,'A',payload,job,1,2)
        else:
            assert decision.require_request(job,payload)==REQUEST
            assert controller._route(root,3,'A',payload,job,1,2).role=='W'


@pytest.mark.parametrize('total,expected', [(3600.,900.),(10000.,1500.)])
def test_explicit_legacy_rework_thresholds_freeze_and_validate_unchanged(total,expected):
    selected=delivery_review.policy(dict(rework_enabled=True,
        min_rework_seconds=900.,rework_fraction=.15))
    job=dict(step=2,role='A',direct_refs=[],
        evidence_return=delivery_review.make('delivery_review',1,0))
    job['delivery_review_state']=delivery_review.freeze_state(job,sources={},selected=selected,
        limits=dict(max_seconds=total,seconds_remaining=expected))
    window=job['delivery_review_state']['window']
    assert selected['min_rework_seconds']==900. and selected['rework_fraction']==.15
    assert window==dict(seconds_remaining=expected,total_seconds=total,rework_seconds=expected)
    before=copy.deepcopy(job)
    delivery_review.validate_state_parent(job,sources={},selected=selected,first_publication=True)
    assert delivery_review.rework_reason(job,action='resume_research') is None
    assert delivery_review.rework_reason(job,seconds_remaining=expected-1,action='resume_research')==(
        'delivery_review_rework_window')
    assert job==before
    with pytest.raises(ValueError,match='parent lineage or policy'):
        delivery_review.validate_state_parent(job,sources={},
            selected=delivery_review.policy(dict(rework_enabled=True)))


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


def test_first_publication_rejects_reset_direct_parent_rework_count(tmp_path,monkeypatch):
    root=gated_instance(tmp_path);chain(root)
    assessor=review(root)
    publish(root,assessor,action='resume_research',request=copy.deepcopy(REQUEST))
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),assessor,1,2)
    freeze=delivery_review.freeze_state
    def reset(job,**kwargs):
        state=freeze(job,**kwargs)
        assert state['resume_research_used']==1
        return dict(state,resume_research_used=0)
    monkeypatch.setattr(delivery_review,'freeze_state',reset)
    before=accepted_budget.read(root)['prepared_count']
    with pytest.raises(ValueError,match='parent lineage'):
        c.build_job(root,4,'W',list(route.parents),instruction=route.instruction)
    head=accepted_budget.read(root)
    assert head['prepared_count']==before and head.row('job/004') is None
    assert not (root/'jobs/004.json').exists()


@pytest.mark.parametrize('known',[False,True])
@pytest.mark.parametrize('action,used',[('resume_research',2),('continue_w',1)])
def test_first_publication_retains_direct_source_lower_bound_even_when_lineage_unknown(known,action,used):
    selected=delivery_review.policy(dict(rework_enabled=True,max_resume_research=3))
    parent=dict(step=2,role='A',direct_refs=[dict(path='inputs/parents/001/conclusion.json')],
        evidence_return=delivery_review.make('delivery_review',1,0),
        delivery_review_state=dict(version=1,lineage_known=known,resume_research_used=1,
            max_resume_research=3,window=dict(seconds_remaining=3600.,total_seconds=3600.,rework_seconds=600.)))
    job=dict(step=3,role='W',direct_refs=[dict(path='inputs/parents/002/conclusion.json')])
    sources={2:dict(job=parent,payload=dict(next_action=action))}
    job['delivery_review_state']=delivery_review.freeze_state(job,sources=sources,selected=selected,limits=None)
    assert job['delivery_review_state']['resume_research_used']==used
    assert job['delivery_review_state']['lineage_known'] is known
    delivery_review.validate_state_parent(job,sources=sources,selected=selected,first_publication=True)
    reset=dict(job,delivery_review_state=dict(job['delivery_review_state'],resume_research_used=used-1))
    with pytest.raises(ValueError,match='parent lineage'):
        delivery_review.validate_state_parent(reset,sources=sources,selected=selected,first_publication=True)
    if not known:
        claimed=dict(job,delivery_review_state=dict(job['delivery_review_state'],lineage_known=True))
        with pytest.raises(ValueError,match='parent lineage'):
            delivery_review.validate_state_parent(claimed,sources=sources,selected=selected,first_publication=True)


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
    delivery_review.validate_state_parent(job,sources=sources,selected=selected,first_publication=True)
    with pytest.raises(ValueError,match='parent lineage'):
        delivery_review.validate_state_parent(
            dict(job,delivery_review_state=dict(job['delivery_review_state'],resume_research_used=0)),
            sources=sources,selected=selected,first_publication=True)
    with pytest.raises(ValueError,match='Invalid immutable delivery review state'):
        delivery_review.validate_state_parent(
            dict(job,delivery_review_state=dict(job['delivery_review_state'],resume_research_used=-1)),
            sources=sources,selected=selected)
    with pytest.raises(ValueError,match='parent lineage'):
        delivery_review.validate_state_parent(
            dict(job,delivery_review_state=dict(job['delivery_review_state'],
                max_resume_research=selected['max_resume_research']+1)),
            sources=sources,selected=selected)


@pytest.mark.parametrize('action',['resume_research','continue_w'])
def test_final_budget_resume_keeps_exact_a_advice_and_rework_lineage_across_skipped_step(
        tmp_path,action):
    from scidiscovery.research_loop import execution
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
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return)
    state=worker['delivery_review_state']
    assert state['version']==1
    assert state['lineage_known'] is True
    assert state['resume_research_used']==int(action=='resume_research')
    assert state['rework_window_seconds']==(240. if action=='continue_w' else 600.)
    task=c.read(c.workspace(root,4)/'science-task.json')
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


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_rework_admission_is_rechecked_only_for_fresh_w_not_accepted_work_or_handoff(tmp_path,monkeypatch,action):
    root=gated_instance(tmp_path);chain(root)
    assessor=review(root);publish(root,assessor,action=action,request=copy.deepcopy(REQUEST))
    route=controller._route(root,3,'A',handoff_state.read_sealed(root,3),assessor,1,2)
    worker=c.build_job(root,4,'W',list(route.parents),instruction=route.instruction,evidence_return=route.evidence_return)
    assert worker['delivery_review_state']['rework_window_seconds']==(240. if action=='continue_w' else 600.)
    anchor=budget.accept_node(root,worker)
    intent=dict(task_ref=c.record_ref(root/'jobs/004.json'),budget_slice=anchor)
    record=c.host_record(c.workspace(root,4))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,4,record,intent)
    snapshot=budget._snapshot
    remaining=dict(seconds=599.)
    monkeypatch.setattr(budget,'_snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=remaining['seconds']))
    if action=='continue_w':
        assert budget.node_admission(root,worker) is None
        remaining['seconds']=240.
        assert budget.node_admission(root,worker) is None
        remaining['seconds']=239.
    assert budget.node_admission(root,worker)=='delivery_review_rework_window'
    assert budget.node_admission(root,worker,intent=intent) is None
    with pytest.raises(budget.NodeBudgetUnavailable,match='delivery_review_rework_window'):
        budget.accept_node(root,worker)
    # An already accepted W can finish and hand its context off under the
    # ordinary research wall; this is not another A-authorized return.
    finish(root,4,'W',list(route.parents),stage_intent='handoff',preserve_native_intent=True)
    following=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,1,2)
    next_worker=c.build_job(root,5,'W',list(following.parents),instruction=following.instruction,
        evidence_return=following.evidence_return)
    assert 'rework_window_seconds' not in next_worker['delivery_review_state']
    assert budget.node_admission(root,next_worker) is None


@pytest.mark.parametrize('action',['continue_w','resume_research'])
def test_crossing_window_after_accepted_a_uses_protected_final_without_new_w(tmp_path,monkeypatch,action):
    root=gated_instance(tmp_path);chain(root)
    job=review(root);publish(root,job,action=action,request=copy.deepcopy(REQUEST))
    snapshot=budget.snapshot
    monkeypatch.setattr(budget,'snapshot',lambda *args,**kwargs:
        dict(snapshot(*args,**kwargs),seconds_remaining=239. if action=='continue_w' else 599.))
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
    locations={}
    for item in archive['files']:
        path=store/item['path'];path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(base64.b64decode(item['data_b64']))
        locations[item['path']]=path
    manifest.pop('host_proof_digest_version',None)
    for entry in manifest['entries']:
        if originals.requires_host_proof_digest(entry) and 'content_sha256' not in entry:
            entry['content_sha256']=originals._content_digest(locations[entry['storage_path']])
    c.write(root/originals.MANIFEST,manifest)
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


@pytest.mark.process_e2e
@pytest.mark.parametrize('decoration',[
    ', registered by W002; SHA256 '+ 'a'*64,
    ', retained at inputs/parents/002/artifacts/train.py; SHA256 '+ 'b'*64,
])
def test_delivery_review_rejects_decorated_existing_candidate_before_seal(tmp_path,monkeypatch,decoration):
    from test_closeout_protocol import scene
    from scidiscovery.research_loop import execution
    root=scene(tmp_path,[])
    job=review(root);record=execution.origin(root,3)
    recommendation='run-1'+decoration
    recommended=copy.deepcopy(accepted_budget.read(root)['search']['a_recommended'])
    consumed=native.usage(root)['observed_tokens']
    monkeypatch.setattr(delivery,'prepare_binding',lambda *args,**kwargs:pytest.fail('Unsealed A must not bind delivery'))
    monkeypatch.setattr(delivery,'invoke',lambda *args,**kwargs:pytest.fail('Unsealed A has no adapter effect'))
    with pytest.raises(OutputRepairRequired) as error:
        publish(root,job,action='deliver',candidate=recommendation)
    assert error.value.request()['code']=='candidate_recommendation_invalid'
    assert c.read(record/'science-output.json')['candidate_recommendation']==recommendation
    retained={path:path.read_bytes() for path in (root/'jobs/003.json',record/'science-output.json',
        record/'native-intent.json',record/'usage.json',record/'native-outcome.json')}
    with pytest.raises(OutputRepairRequired) as repeated:
        c.seal_result(root,3)
    assert repeated.value.request()['code']=='candidate_recommendation_invalid'
    assert all(path.read_bytes()==raw for path,raw in retained.items())
    assert not (record/'result-identity.json').exists() and not (record/'result.json').exists()
    assert accepted_budget.read(root)['prefix']['cutoff']==2
    assert accepted_budget.read(root)['search']['a_recommended']==recommended
    assert accepted_budget.native_attempt(root,3,record)['meter']==dict(input_tokens=7,cached_input_tokens=2,output_tokens=3)
    assert native.usage(root)['observed_tokens']==consumed+10
    assert not budget.closeout_state(root)['actions']
    assert not (root/'host-delivery/binding.json').exists() and not (root/'runs/submitted.json').exists()
    assert not (root/'jobs/004.json').exists()


@pytest.mark.process_e2e
def test_delivery_review_corrupt_short_candidate_index_is_hard_integrity_failure(tmp_path,monkeypatch):
    from test_closeout_protocol import scene
    from scidiscovery.research_loop import execution
    root=scene(tmp_path,[])
    job=review(root);record=execution.origin(root,3)
    prefix=job['history']['prefix']
    version=root/accepted_prefix.MEMBERS/accepted_prefix._view_key(prefix)/'candidate-short-alias-version.json'
    c.write(version,dict(version=999))
    recommended=copy.deepcopy(accepted_budget.read(root)['search']['a_recommended'])
    monkeypatch.setattr(delivery,'prepare_binding',lambda *args,**kwargs:pytest.fail('Corrupt index must not bind delivery'))
    monkeypatch.setattr(delivery,'invoke',lambda *args,**kwargs:pytest.fail('Corrupt index has no adapter effect'))
    with pytest.raises(ValueError,match='^Candidate short reference index version changed$') as error:
        publish(root,job,action='deliver',candidate='C001')
    assert not isinstance(error.value,OutputRepairRequired)
    assert c.read(version)==dict(version=999)
    assert not (record/'result-identity.json').exists() and not (record/'result.json').exists()
    assert not (record/'continuations').exists()
    assert accepted_budget.read(root)['prefix']['cutoff']==2
    assert accepted_budget.read(root)['search']['a_recommended']==recommended
    assert not budget.closeout_state(root)['actions']
    assert not (root/'host-delivery/binding.json').exists() and not (root/'runs/submitted.json').exists()
    assert not (root/'jobs/004.json').exists()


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
    assert 'inputs/parents/003/' not in second['instruction']
    assert 'choose resume_research' not in second['instruction']
    assert 'delivery_selection' in second['instruction']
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
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE in final_task['role_contract']
    assert guidance.DELIVERY_CANDIDATE_COMPARISON in final_task['role_contract']
    assert c.read(c.host_record(c.workspace(root,3))/'science-output.json')['decision_request']==request


def test_handoff_cold_route_and_parent_binding_cannot_reset_correction(tmp_path):
    root=current_instance(tmp_path);chain(root)
    first=review(root);publish(root,first,request=copy.deepcopy(REQUEST))
    binding=delivery_review.make('delivery_correction',3,1)
    correction=controller._route(root,3,'A',handoff_state.read_sealed(root,3),first,1,2)
    job=c.build_job(root,4,'W',[1,2,3],instruction=correction.instruction,evidence_return=binding)
    finish(root,4,'W',[1,2,3],stage_intent='handoff')
    route=controller._route(root,4,'W',handoff_state.read_sealed(root,4),job,1,2)
    controller._save_route(root,4,route,resumed=None)
    saved=controller._saved_route(root,first_step=1,resumed=None,head=accepted_budget.read(root))
    assert saved['route']['evidence_return']==delivery_review.make('delivery_correction',4,1)
    next_job=c.build_job(root,5,'W',list(route.parents),evidence_return=route.evidence_return,instruction=route.instruction)
    assert delivery_review.binding(next_job)['corrections_used']==1
    assert 'A step 003' in next_job['instruction']
    work=c.workspace(root,5)
    assert 'inputs/parents/003/' not in next_job['instruction']
    assert not (work/'inputs/parents/003/conclusion.json').exists()
    # The reviewer request remains reachable in the handed-off W's public history.
    from scidiscovery.research_loop import originals
    key=originals.identity_key(next_job['history']['prefix']['branch'])
    public=root/next_job['history']['prefix']['visibility_root']['path']
    source=c.read(public/f'nodes/{key}/003/scientific-original.json')
    assert source['decision_request']==REQUEST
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


@pytest.mark.parametrize('key,foreign',[('current_w','current_h'),('current_h','current_w')])
def test_assessment_current_parent_role_rejected_by_semantic_validator(tmp_path,key,foreign):
    root=current_instance(tmp_path);chain(root);job=review(root)
    base=c.settings(root);head=accepted_budget.read(root)
    facts=c.load_validated_input_facts(root,c.workspace(root,3),job,base=base,policy=base,head=head)
    sources=facts['sources']
    members={step:accepted_prefix.member(root,accepted_prefix.for_job(job),step) for step in sources}
    changed=copy.deepcopy(job)
    changed['assessment_handoff'][key]=job['assessment_handoff'][foreign]
    with pytest.raises(ValueError,match='exact W/H decision lineage'):
        c._validate_assessment_handoff(root,changed,base=base,head=head,sources=sources,members=members)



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


@pytest.mark.parametrize('changed',['missing_state','invalid_count','invalid_lineage','limit','window','missing_owner','false_owner'])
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
    elif changed=='invalid_count':original['delivery_review_state']['resume_research_used']=-1
    elif changed=='invalid_lineage':original['delivery_review_state']['lineage_known']='unknown'
    elif changed=='limit':original['delivery_review_state']['max_resume_research']+=1
    elif changed=='window':original['delivery_review_state']['window']['rework_seconds']+=1
    elif changed=='missing_owner':original.pop('worker_delivery_owner')
    else:original['worker_delivery_owner']=False
    base=c.settings(child);head=accepted_budget.read(child)
    policy=c.settings_for_job(child,admitted,base=base,head=head)
    with pytest.raises(ValueError,match='immutable.*state|parent lineage|delivery owner'):
        fork_runtime._load_selected_base_facts(child,selected,base=base,policy=policy,head=head)


def test_unavailable_consultation_cursor_uses_inherited_completed_job(tmp_path,monkeypatch):
    from scidiscovery.research_loop import originals
    source=dict(step=2,role='W')
    payload=dict(role='W',stage_intent='extract')
    accepted_head=accepted_budget.AcceptedState(tmp_path,dict(seq=0),base={})
    origin=tmp_path/'original'
    identity=dict(goal_id='inherited-consultation',settings_ref=dict(path=str(origin/'settings.json')))
    c.write(tmp_path/originals.MANIFEST,dict(version=2,kind='scientific_fork',entries=[],
        origins={originals.identity_key(identity):dict(identity=identity,original_root=str(origin))},
        prefix_entries=[dict(step=2,origin_identity=identity)]))
    saved=dict(completed=2,current_h=None,current_w=2,next_step=4,
        route=dict(role='W',parents=[2],instruction='Retain the exact unavailable-advice return.',
            evidence_return=None,correction_request=None,author_correction=None))
    def unavailable(root,*,head):
        assert root==tmp_path and head is accepted_head
        return dict(route=saved)
    def source_job(owner):
        assert owner.inherited and owner.step==2 and owner.origin_identity==identity
        assert owner.original_root==str(origin) and owner.storage_root==tmp_path/originals.FORK_DIRECTORY
        owners.append(owner)
        return source
    def read_sealed(root,step,*,owner):
        assert root==tmp_path and step==2
        sealed_owners.append(owner)
        return payload
    owners=[];sealed_owners=[]
    monkeypatch.setattr(accepted_budget,'unavailable_consultation',unavailable)
    monkeypatch.setattr(originals,'source_job',source_job)
    monkeypatch.setattr(handoff_state,'read_sealed',read_sealed)
    cursor=controller._recover_cursor(tmp_path,fork=None,resumed=None,head=accepted_head,events=[])
    assert cursor.source_job is source and cursor.last is payload
    assert cursor.completed==2 and cursor.first_step==4 and list(cursor.route.parents)==[2]
    assert len(owners)==len(sealed_owners)==1 and sealed_owners[0] is owners[0]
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
    assert 'worker_continuity_version' not in worker
    if rework_enabled:
        state=worker['delivery_review_state']
        assert state['version']==1 and state['lineage_known'] is True
        assert state['resume_research_used']==int(action=='resume_research')
        assert state['rework_window_seconds']==(delivery_review.correction_window_seconds(assessor['delivery_review_state']['window'])
            if action=='continue_w' else assessor['delivery_review_state']['window']['rework_seconds'])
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
    assert 'worker_continuity_version' not in worker
    state=worker['delivery_review_state']
    assert state['version']==1 and state['lineage_known'] is True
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
    assert 'worker_continuity_version' not in admitted
    assert admitted['delivery_review_state']['version']==1 and admitted['delivery_review_state']['lineage_known'] is True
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
    assert 'worker_continuity_version' not in worker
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
    assert 'worker_continuity_version' not in worker
    finish(root,4,'W',list(route.parents),stage_intent='decision',
        text='Addressed the requested verification check against the original criterion.')
    following=controller._route(root,4,'W',handoff_state.read_sealed(root,4),worker,None,1)
    final=c.build_job(root,5,'A',list(following.parents),instruction=following.instruction,
        evidence_return=following.evidence_return)
    assert 'assessment_handoff_version' not in final
    reassessment=final['assessment_handoff']['reassessment']
    assert reassessment['previous_a']['step']==2
    assert reassessment['previous_a']['next_action']==action
    assert reassessment['previous_a']['decision_request']==REQUEST
    assert c._load_delivery_review_phase(root,final,base=c.settings(root),sources={},members={})=='reassessment'
    without_handoff={key:value for key,value in final.items() if key!='assessment_handoff'}
    assert c._load_delivery_review_phase(root,without_handoff,base=c.settings(root),sources={},members={})=='reassessment'
    assert guidance.DELIVERY_REASSESSMENT_CONVERGENCE in final['role_purpose_instruction']
    assert guidance.DELIVERY_CANDIDATE_COMPARISON in final['role_purpose_instruction']
    final_task=c.read(c.workspace(root,5)/'science-task.json')
    assert final_task['role_contract']==final['role_purpose_instruction']
    assert final_task['assessment_handoff']['reassessment']['previous_a']['step']==2
    c._validate_inputs(root,c.workspace(root,5),final)
    c.load_validated_input_facts(root,c.workspace(root,5),final,base=c.settings(root),
        policy=c.settings(root,final),head=accepted_budget.read(root))


def test_continuity_predicates_single_source_of_truth():
    from scidiscovery.research_loop import continuation
    refs_12=[dict(path='inputs/parents/001/conclusion.json'),dict(path='inputs/parents/002/conclusion.json')]
    correction=delivery_review.make('delivery_correction',2,1)
    def w_job(step=4,refs=refs_12,**extra):
        return dict(step=step,role='W',direct_refs=refs,**extra)

    # Ordinary W3 with normal_resume=None resolves to step - 1 (2) and is not gap-resumed.
    w3=w_job(step=3,refs=refs_12,normal_resume=None)
    assert continuation.direct_parent_step(w3)==2
    assert continuation.advice_parent_step(w3)==2
    assert continuation.is_gap_resumed(w3) is False

    # Non-W roles always resolve direct/advice parent to step - 1.
    a4=dict(step=4,role='A',direct_refs=refs_12)
    assert continuation.direct_parent_step(a4)==3
    assert continuation.advice_parent_step(a4)==3
    assert continuation.is_gap_resumed(a4) is False
    assert continuation.is_gap_resumed(dict(a4,normal_resume=dict(seq=1))) is True

    # Plain W4 without normal_resume or matching worker_continuation stays at step - 1 (3).
    plain_w4=w_job()
    assert continuation.direct_parent_step(plain_w4)==3
    assert continuation.advice_parent_step(plain_w4)==3
    assert continuation.is_gap_resumed(plain_w4) is False

    # Gap-resumed W4 via normal_resume resolves to latest direct parent (2).
    resumed_w4=w_job(normal_resume=dict(seq=1))
    assert continuation.direct_parent_step(resumed_w4)==2
    assert continuation.advice_parent_step(resumed_w4)==2
    assert continuation.is_gap_resumed(resumed_w4) is True
    assert continuation.direct_parent_step(w_job(refs=[],normal_resume=dict(seq=1)))==3
    assert continuation.advice_parent_step(w_job(refs=[],normal_resume=dict(seq=1)))==3
    assert continuation.is_gap_resumed(w_job(refs=[],normal_resume=dict(seq=1))) is True

    # Gap-resumed W4 across a skipped FINAL via worker_continuation (e.g., forked selected W4)
    # resolves to 2 only when step - 1 is absent and advice_step matches latest direct parent.
    bound_w4=w_job(worker_continuation=dict(version=1,requester_step=1,advice_step=2))
    assert continuation.direct_parent_step(bound_w4)==2
    assert continuation.advice_parent_step(bound_w4)==2
    assert continuation.is_gap_resumed(bound_w4) is True

    # Including step - 1 in direct_refs means there is no skipped-FINAL gap.
    contiguous_w4=w_job(
        refs=[*refs_12,dict(path='inputs/parents/003/conclusion.json')],
        worker_continuation=dict(version=1,requester_step=1,advice_step=2))
    assert continuation.direct_parent_step(contiguous_w4)==3
    assert continuation.advice_parent_step(contiguous_w4)==3
    assert continuation.is_gap_resumed(contiguous_w4) is False

    # Empty direct_refs cannot satisfy advice_step == latest < step.
    empty_bound_w4=w_job(refs=[],worker_continuation=dict(version=1,requester_step=1,advice_step=2))
    assert continuation.direct_parent_step(empty_bound_w4)==3
    assert continuation.advice_parent_step(empty_bound_w4)==3
    assert continuation.is_gap_resumed(empty_bound_w4) is False

    # Tampered or non-int advice_step and malformed worker_continuation are rejected.
    for tampered_step in (1,3,4,0,-1,True,False,2.0,'2',None):
        bad=w_job(worker_continuation=dict(version=1,requester_step=1,advice_step=tampered_step))
        assert continuation.direct_parent_step(bad)==3
        assert continuation.advice_parent_step(bad)==3
        assert continuation.is_gap_resumed(bad) is False
    for bad_binding in ('v1',2,[2],None):
        bad=w_job(worker_continuation=bad_binding)
        assert continuation.direct_parent_step(bad)==3
        assert continuation.advice_parent_step(bad)==3
        assert continuation.is_gap_resumed(bad) is False

    # Delivery correction predicate depends on role, delivery_correction scope, and context/continuation.
    w4_corr=w_job(evidence_return=correction)
    assert continuation.is_first_delivery_correction(w4_corr,same_context=False,continuation_active=False) is True
    assert continuation.is_first_delivery_correction(w4_corr,same_context=True,continuation_active=True) is True
    assert continuation.is_first_delivery_correction(w4_corr,same_context=True,continuation_active=False) is False
    assert continuation.is_first_delivery_correction(plain_w4,same_context=False,continuation_active=False) is False
    assert continuation.is_first_delivery_correction(
        dict(a4,evidence_return=delivery_review.make('delivery_review',2,0)),
        same_context=False,continuation_active=False) is False


def test_frozen_task_recovery_never_regenerates_summaries_or_role_contract(tmp_path, monkeypatch):
    from scidiscovery.research_loop import guidance

    # 1) Build a real Protocol 34 W1 -> A2 -> W3 -> A4 delivery reassessment chain.
    reassess_root = gated_instance(tmp_path / 'reassess')
    finish(reassess_root, 1, 'W', [], stage_intent='decision', files={'candidate.txt': 'v1'})
    a2 = review(reassess_root, step=2, source=1, parents=[1])
    publish(reassess_root, a2, action='resume_research', request=copy.deepcopy(REQUEST),
        science='Material gap needs targeted verification before delivery.')
    r3 = controller._route(reassess_root, 2, 'A', handoff_state.read_sealed(reassess_root, 2), a2, None, 1)
    w3 = c.build_job(reassess_root, 3, r3.role, list(r3.parents), instruction=r3.instruction,
        evidence_return=r3.evidence_return)
    finish(reassess_root, 3, 'W', list(r3.parents), stage_intent='decision', files={'candidate.txt': 'v2'})
    r4 = controller._route(reassess_root, 3, 'W', handoff_state.read_sealed(reassess_root, 3), w3, None, 1)
    a4 = c.build_job(reassess_root, 4, r4.role, list(r4.parents), instruction=r4.instruction,
        evidence_return=r4.evidence_return)
    assert 'reassessment' in a4['assessment_handoff']
    assert a4['assessment_handoff']['reassessment']['previous_a']['step'] == 2
    assert 'role_purpose_instruction' in a4 and 'delivery_review_state' in a4

    # 2) Build a real Protocol 34 W delivery correction task.
    corr_root = gated_instance(tmp_path / 'correction')
    finish(corr_root, 1, 'W', [], stage_intent='decision', files={'candidate.txt': 'v1'})
    a2_corr = review(corr_root, step=2, source=1, parents=[1])
    publish(corr_root, a2_corr, action='continue_w', request=copy.deepcopy(REQUEST),
        science='One bounded check is needed before delivery.')
    r3_corr = controller._route(corr_root, 2, 'A', handoff_state.read_sealed(corr_root, 2), a2_corr, None, 1)
    w3_corr = c.build_job(corr_root, 3, r3_corr.role, list(r3_corr.parents), instruction=r3_corr.instruction,
        evidence_return=r3_corr.evidence_return)
    assert delivery_review.scope(w3_corr) == 'delivery_correction'
    assert 'role_purpose_instruction' in w3_corr and 'delivery_review_state' in w3_corr

    def forbidden(*args, **kwargs):
        raise AssertionError('must not regenerate frozen handoff/display on recovery')

    monkeypatch.setattr(c, '_assessment_handoff', forbidden)
    monkeypatch.setattr(c, '_assessment_reassessment', forbidden)
    monkeypatch.setattr(c, '_parent_view', forbidden)
    monkeypatch.setattr(c, '_science_view', forbidden)
    monkeypatch.setattr(guidance, 'role_contract', forbidden)
    monkeypatch.setattr(native, 'role_contract', forbidden)
    monkeypatch.setattr(delivery_review, 'freeze_state', forbidden)
    monkeypatch.setattr(delivery_review, '_lineage', forbidden)

    # Recovery validation, idempotent reload, and request rendering must all succeed.
    reassess_base = c.settings(reassess_root)
    reassess_head = accepted_budget.read(reassess_root)
    reassess_policy = c.settings_for_job(reassess_root, a4, base=reassess_base, head=reassess_head)
    work4 = c.workspace(reassess_root, 4)
    c.load_validated_input_facts(reassess_root, work4, a4,
        base=reassess_base, policy=reassess_policy, head=reassess_head)
    assert c.build_job(reassess_root, 4, r4.role, list(r4.parents), instruction=r4.instruction,
        evidence_return=r4.evidence_return) == a4
    task4 = c.read(work4 / 'science-task.json')
    for backend_name, transport in (('codex', 'developer'), ('protocol', 'prompt')):
        prompt, instruction, schema = native.render_scientific_request(a4, task4, {},
            backend_name=backend_name, instruction_transport=transport)
        assert json.dumps(a4['role_purpose_instruction'], ensure_ascii=False) in (prompt + '\n' + instruction)
        assert 'next_action' in schema['properties']

    corr_base = c.settings(corr_root)
    corr_head = accepted_budget.read(corr_root)
    corr_policy = c.settings_for_job(corr_root, w3_corr, base=corr_base, head=corr_head)
    work3_corr = c.workspace(corr_root, 3)
    c.load_validated_input_facts(corr_root, work3_corr, w3_corr,
        base=corr_base, policy=corr_policy, head=corr_head)
    assert c.build_job(corr_root, 3, r3_corr.role, list(r3_corr.parents), instruction=r3_corr.instruction,
        evidence_return=r3_corr.evidence_return) == w3_corr
    task3_corr = c.read(work3_corr / 'science-task.json')
    for backend_name, transport in (('codex', 'developer'), ('protocol', 'prompt')):
        prompt, instruction, schema = native.render_scientific_request(w3_corr, task3_corr, {},
            backend_name=backend_name, instruction_transport=transport)
        assert json.dumps(w3_corr['role_purpose_instruction'], ensure_ascii=False) in (prompt + '\n' + instruction)
        assert 'stage_intent' in schema['properties']

    # Recovery preserves the authentic sealed prose rather than regenerating it.
    frozen = c.read_accepted_task(reassess_root, 4, head=reassess_head)
    assert frozen['science_task'] == task4
    assert frozen['job']['assessment_handoff'] == a4['assessment_handoff']
    assert frozen['job']['role_purpose_instruction'] == a4['role_purpose_instruction']


def test_frozen_delivery_review_state_gates_ui_routing_and_admission_consistently(tmp_path, monkeypatch):
    # Case 1: resume_research_used >= max_resume_research on frozen delivery_review_state.
    limit_root = instance(tmp_path / 'limit', strategy=3,
        delivery_review_policy=dict(rework_enabled=True, max_resume_research=1))
    chain(limit_root)
    a3 = review(limit_root)
    publish(limit_root, a3, action='resume_research', request=copy.deepcopy(REQUEST))
    r4 = controller._route(limit_root, 3, 'A', handoff_state.read_sealed(limit_root, 3), a3, 1, 2)
    c.build_job(limit_root, 4, 'W', list(r4.parents), instruction=r4.instruction)
    finish(limit_root, 4, 'W', list(r4.parents), stage_intent='decision')
    a5 = review(limit_root, step=5, source=4, parents=[1, 4])
    assert a5['delivery_review_state']['resume_research_used'] == 1
    assert a5['delivery_review_state']['max_resume_research'] == 1

    # Case 2: seconds_remaining < rework_window_seconds on both delivery_review A and fresh rework W.
    window_root = gated_instance(tmp_path / 'window')
    chain(window_root)
    a3_open = review(window_root)
    publish(window_root, a3_open, action='resume_research', request=copy.deepcopy(REQUEST))
    r4_open = controller._route(window_root, 3, 'A', handoff_state.read_sealed(window_root, 3), a3_open, 1, 2)
    w4_rework = c.build_job(window_root, 4, 'W', list(r4_open.parents), instruction=r4_open.instruction)
    assert w4_rework['delivery_review_state']['rework_window_seconds'] == 600.

    window_a_root = gated_instance(tmp_path / 'window-a')
    chain(window_a_root)
    real_snapshot = budget._snapshot
    monkeypatch.setattr(budget, '_snapshot', lambda *args, **kwargs:
        dict(real_snapshot(*args, **kwargs), seconds_remaining=239., max_seconds=3600.))
    a3_closed = review(window_a_root)
    assert a3_closed['delivery_review_state']['window']['seconds_remaining'] == 239.
    assert a3_closed['delivery_review_state']['window']['rework_seconds'] == 600.

    # All downstream gates must rely solely on frozen delivery_review_state, never calling freeze_state.
    monkeypatch.setattr(delivery_review, 'freeze_state',
        lambda *args, **kwargs: pytest.fail('Gating must read frozen delivery_review_state, not freeze_state'))

    # Rework count limit: rework_reason, schema/UI actions, and controller._route all refuse consistently.
    assert delivery_review.rework_reason(a5) == 'delivery_review_rework_limit'
    assert c.result_schema('A', **c.response_options(a5))['properties']['next_action']['enum'] == ['deliver', 'finish']
    for action in ('resume_research', 'continue_w'):
        with pytest.raises(ValueError, match='rework is closed'):
            controller._route(limit_root, 5, 'A', dict(next_action=action), a5, 1, 4)

    # Rework window exhausted: rework_reason, schema/UI actions, controller._route, and budget.node_admission
    # all refuse consistently.
    assert delivery_review.rework_reason(a3_closed) == 'delivery_review_rework_window'
    assert c.result_schema('A', **c.response_options(a3_closed))['properties']['next_action']['enum'] == ['deliver', 'finish']
    for action in ('resume_research', 'continue_w'):
        with pytest.raises(ValueError, match='rework is closed'):
            controller._route(window_a_root, 3, 'A', dict(next_action=action), a3_closed, 1, 2)

    assert delivery_review.rework_reason(w4_rework, seconds_remaining=599.) == 'delivery_review_rework_window'
    assert budget.node_admission(window_root, w4_rework) == 'delivery_review_rework_window'
    with pytest.raises(budget.NodeBudgetUnavailable, match='delivery_review_rework_window'):
        budget.accept_node(window_root, w4_rework)


def test_frozen_task_recovery_negative_controls_still_fail_closed(tmp_path, monkeypatch):
    # Prepare a real W1 -> A2 -> W3 -> A4 reassessment chain with a bound deliverable file.
    root = gated_instance(tmp_path / 'controls')
    finish(root, 1, 'W', [], stage_intent='decision', files={'candidate.bin': 'original-v1\n'})
    a2 = review(root, step=2, source=1, parents=[1])
    publish(root, a2, action='resume_research', request=copy.deepcopy(REQUEST))
    r3 = controller._route(root, 2, 'A', handoff_state.read_sealed(root, 2), a2, None, 1)
    w3 = c.build_job(root, 3, r3.role, list(r3.parents), instruction=r3.instruction,
        evidence_return=r3.evidence_return)
    finish(root, 3, 'W', list(r3.parents), stage_intent='decision', files={'candidate.bin': 'original-v2\n'})
    r4 = controller._route(root, 3, 'W', handoff_state.read_sealed(root, 3), w3, None, 1)
    a4 = c.build_job(root, 4, r4.role, list(r4.parents), instruction=r4.instruction,
        evidence_return=r4.evidence_return)
    base = c.settings(root)
    head = accepted_budget.read(root)
    policy = c.settings_for_job(root, a4, base=base, head=head)
    work4 = c.workspace(root, 4)
    task4_path = work4 / 'science-task.json'
    orig_task4 = c.read(task4_path)
    facts=c.load_validated_input_facts(root, work4, a4, base=base, policy=policy, head=head)
    sources=facts['sources']
    members={step:accepted_prefix.member(root,accepted_prefix.for_job(a4),step) for step in sources}

    # Semantic validation sees already loaded facts directly, so these cases
    # cannot pass merely because a generic accepted-task seal rejected edits.
    c._validate_assessment_handoff(root,a4,base=base,head=head,sources=sources,members=members)
    bad_step = copy.deepcopy(a4)
    bad_step['assessment_handoff']['reassessment']['previous_a']['step'] = 99
    with pytest.raises(ValueError, match='exact W/H decision lineage'):
        c._validate_assessment_handoff(root,bad_step,base=base,head=head,sources=sources,members=members)

    bad_origin = copy.deepcopy(a4)
    bad_origin['assessment_handoff']['reassessment']['previous_a']['original'] = (
        'inputs/history/nodes/foreign-instance/002/science.json')
    with pytest.raises(ValueError, match='exact W/H decision lineage'):
        c._validate_assessment_handoff(root,bad_origin,base=base,head=head,sources=sources,members=members)

    bad_role = copy.deepcopy(a4)
    w3_original = a4['assessment_handoff']['reassessment']['previous_a']['original'].replace('/002/', '/003/')
    bad_role['assessment_handoff']['reassessment']['previous_a']['step'] = 3
    bad_role['assessment_handoff']['reassessment']['previous_a']['original'] = w3_original
    with pytest.raises(ValueError, match='exact W/H decision lineage'):
        c._validate_assessment_handoff(root,bad_role,base=base,head=head,sources=sources,members=members)

    bad_parent = copy.deepcopy(a4)
    bad_parent['direct_refs'] = [dict(path='inputs/parents/099/conclusion.json', size_bytes=1)]
    with pytest.raises(ValueError, match='exact W/H decision lineage'):
        c._validate_assessment_handoff(root,bad_parent,base=base,head=head,sources=sources,members=members)

    # Preserve an independent proof that edits to the persisted task are sealed.
    bad_step_task = copy.deepcopy(orig_task4)
    bad_step_task['assessment_handoff']['reassessment']['previous_a']['step'] = 99
    c.write(task4_path, bad_step_task)
    with pytest.raises(ValueError, match='Accepted scientific task seal changed'):
        c.load_validated_input_facts(root, work4, bad_step, base=base, policy=policy, head=head)

    c.write(task4_path, orig_task4)

    # (c) Mutate frozen delivery_review_state / execution config, and revoke budget launch admission.
    bad_policy_state = copy.deepcopy(a4)
    bad_policy_state['delivery_review_state']['max_resume_research'] += 1
    with pytest.raises(ValueError, match='parent lineage or policy'):
        c.load_validated_input_facts(root, work4, bad_policy_state, base=base, policy=policy, head=head)

    bad_exec = copy.deepcopy(a4)
    bad_exec['experiment_mode'] = 'local' if a4.get('experiment_mode') != 'local' else 'external'
    with pytest.raises(ValueError, match='experiment mode'):
        c.load_validated_input_facts(root, work4, bad_exec, base=base, policy=policy, head=head)

    bad_cfg = copy.deepcopy(a4)
    bad_cfg['execution_config_record'] = dict(executor='forged')
    with pytest.raises(ValueError, match='execution selection'):
        c.load_validated_input_facts(root, work4, bad_cfg, base=base, policy=policy, head=head)

    revoked_root = gated_instance(tmp_path / 'revoked')
    chain(revoked_root)
    a3_rev = review(revoked_root)
    publish(revoked_root, a3_rev, action='resume_research', request=copy.deepcopy(REQUEST))
    r4_rev = controller._route(revoked_root, 3, 'A', handoff_state.read_sealed(revoked_root, 3), a3_rev, 1, 2)
    w4_rev = c.build_job(revoked_root, 4, 'W', list(r4_rev.parents), instruction=r4_rev.instruction)
    real_snapshot = budget._snapshot
    with monkeypatch.context() as mp:
        mp.setattr(budget, '_snapshot', lambda *args, **kwargs:
            dict(real_snapshot(*args, **kwargs), seconds_remaining=0.))
        assert budget.node_admission(revoked_root, w4_rev) == 'delivery_review_rework_window'
        with pytest.raises(budget.NodeBudgetUnavailable, match='delivery_review_rework_window'):
            budget.accept_node(revoked_root, w4_rev)

    # (a) Replace a bound candidate original file with different bytes/size -> fail closed.
    artifact = c.workspace(root, 3) / 'artifacts/candidate.bin'
    assert any(row['path'] == 'inputs/parents/003/artifacts/candidate.bin' for row in a4['direct_materials'])
    artifact.chmod(0o600)
    artifact.write_bytes(b'replaced-candidate-bytes-with-different-length!\n')
    with pytest.raises(ValueError):
        c.load_validated_input_facts(root, work4, a4, base=base, policy=policy, head=head)


@pytest.mark.parametrize('total,rework,expected',[(None,600.,240.),(3600.,600.,240.),
    (10000.,1000.,500.),(3600.,120.,120.),(None,0.,0.)])
def test_correction_window_uses_frozen_total_and_never_exceeds_research_window(total,rework,expected):
    window=dict(seconds_remaining=None,total_seconds=total,rework_seconds=rework)
    before=dict(window)
    assert delivery_review.correction_window_seconds(window)==expected
    assert window==before


@pytest.mark.parametrize('remaining,choices',[(599.,['deliver','finish']),
    (240.,['deliver','finish']),(239.,['deliver','finish']),
    (600.,['deliver','finish','resume_research'])])
def test_used_correction_leaves_only_full_research_window(remaining,choices):
    job=dict(step=3,role='A',evidence_return=delivery_review.make('delivery_review',2,1),
        delivery_review_state=dict(version=1,lineage_known=True,resume_research_used=0,
            max_resume_research=2,window=dict(seconds_remaining=remaining,total_seconds=3600.,rework_seconds=600.)))
    assert c.result_schema('A',**c.response_options(job))['properties']['next_action']['enum']==choices
    assert delivery_review.rework_reason(job,action='continue_w')=='delivery_review_correction_used'
    assert (delivery_review.rework_reason(job) is None)==(remaining>=600.)
    if remaining >= 600.:
        contract = guidance.role_contract(job)
        assert 'The single continue_w correction has already been used' in contract
        assert 'use resume_research for any remaining returnable gap' in contract and 'do not request continue_w' in contract
        assert 'Use continue_w only' not in contract
