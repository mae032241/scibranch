"""W-selected memory retains conditional evidence and exact provenance."""
import copy
import json
from pathlib import Path

import pytest

from scidiscovery.research_loop import accepted_prefix, accepted_search, contracts as c, history, lineage, research_memory


def selected_memory():
    return dict(question='Is the apparent plateau an optimizer failure?',candidates=[dict(
        candidate='W001-C001/artifacts/model',data='adaptive public split',evaluation='loss on retained public rows',
        evidence=[dict(ref='inputs/history/observation.json',relation='opposes',note='Only failed when initialization was zero')],
        failure_condition='Zero initialization under this optimizer',open_question='Does another initialization retain the effect?',
        limitations=['No independent final sample'])])


def memory_facts():
    identity='W001-C001/artifacts/model'
    return dict(candidates={json.dumps(identity,ensure_ascii=False,sort_keys=True):identity},
        references={'inputs/history/observation.json':'inputs/history/observation.json'})


@pytest.mark.parametrize('question,criterion',[
    ('What structures appear in a first run?','Use the observed structure to choose the next representation'),
    ('Does the optimizer fail before evaluating the candidate?','A pre-evaluation error changes implementation work'),
])
def test_discovery_and_diagnostic_questions_require_no_hypothesis_pair(question,criterion):
    value=dict(question=question,change_criterion=criterion)
    assert research_memory.experiment_question(value)==value
    empty=research_memory.project(dict(question=question,candidates=[]),**memory_facts(),source=dict(original='science.json'))
    assert empty['candidates']==[] and empty['diagnostics']==[]


def test_competing_candidate_memory_keeps_negative_conditions_limits_and_source():
    value=selected_memory();before=copy.deepcopy(value);facts=memory_facts()
    source=dict(source_step=1,source_role='W',original='inputs/history/001/scientific-original.json')
    projected=research_memory.project(value,**facts,source=source)
    row=projected['candidates'][0]
    assert value==before
    assert row['failure_condition']==value['candidates'][0]['failure_condition']
    assert row['evidence'][0]['relation']=='opposes'
    assert row['evidence'][0]['note']=='Only failed when initialization was zero'
    assert row['limitations']==['No independent final sample']
    assert row['source']==dict(source,pointer='/research_memory/candidates/0')
    assert 'permission' not in projected and 'qualified' not in projected


def test_advisory_next_step_keeps_action_and_reason_without_changing_required_memory():
    value=selected_memory()
    value['next_step']=dict(action='Try a nonzero initialization',reason='The existing negative is conditional on zero initialization')
    projected=research_memory.project(value,**memory_facts(),source={'original':'science.json'})
    assert projected['next_step']==value['next_step'] and projected['diagnostics']==[]
    value['next_step']=dict(action='Retry')
    invalid=research_memory.project(value,**memory_facts(),source={'original':'science.json'})
    assert 'next_step' not in invalid
    assert invalid['diagnostics']==[dict(pointer='/research_memory/next_step',reason='invalid_next_step_shape')]
    assert invalid['candidates']==projected['candidates']


@pytest.mark.parametrize('collections',[{},dict(candidates=[]),dict(clues=[]),dict(candidates=[],clues=[])])
@pytest.mark.parametrize('next_step',[None,dict(action='Read retained residuals',reason='Distinguish the main error source')])
def test_question_snapshot_without_collections_projects_and_replaces_prior_rows(collections,next_step):
    value=dict(question='Distinguish the main error source',**collections)
    if next_step is not None:value['next_step']=next_step
    source={'original':'new-science.json'}
    projected=research_memory.project(value,**memory_facts(),source=source)
    assert projected==dict(source=source,question=value['question'],candidates=[],clues=[],diagnostics=[],
        **({'next_step':next_step} if next_step is not None else {}))
    prior_value=selected_memory()
    prior_value['clues']=[dict(observed_fact='Only zero initialization failed',
        evidence=prior_value['candidates'][0]['evidence'])]
    prior_value['next_step']=dict(action='Old proposed action',reason='Old reasoning')
    prior=dict(candidate_memory=research_memory.project(prior_value,**memory_facts(),source={'original':'prior.json'}))
    before=copy.deepcopy(prior)
    retained=research_memory.retain(prior,dict(role='W',research_strategy_version=3),dict(research_memory=value),
        source=source,facts=memory_facts())
    assert prior==before
    assert retained['question']==value['question'] and retained['source']==source
    assert retained['candidates']==retained['clues']==retained['diagnostics']==[]
    assert retained.get('next_step')==next_step and 'update_diagnostics' not in retained
    preview=research_memory.preview({},memory=retained,source=source)
    assert preview['question']==value['question'] and preview['next_step']==next_step
    assert preview['candidates']==preview['clues']==[]
    assert 'permission' not in retained and 'next_action' not in retained


@pytest.mark.parametrize('payload',[{},dict(research_memory=None)])
def test_omitted_or_null_whole_memory_keeps_prior_snapshot(payload):
    value=selected_memory()
    value['next_step']=dict(action='Read retained residuals',reason='Distinguish the main error source')
    prior=dict(candidate_memory=research_memory.project(value,**memory_facts(),source={'original':'prior.json'}))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),payload,
        source={'original':'new-science.json'},facts=None)
    assert result==prior['candidate_memory'] and result is not prior['candidate_memory']


@pytest.mark.parametrize('optional,reason',[
    (dict(candidates=None),'invalid_memory_shape'),
    (dict(clues=None),'invalid_memory_shape'),
    (dict(next_step=dict(action='Read residuals')),'invalid_next_step_shape'),
    (dict(next_step=dict(action='Read residuals',reason=' ')),'invalid_next_step_shape'),
])
def test_malformed_question_snapshot_retains_prior_instead_of_clearing_rows(optional,reason):
    prior=dict(candidate_memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'prior.json'}))
    value=dict(question='A new question',**optional)
    source={'original':'new-science.json'}
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),dict(research_memory=value),
        source=source,facts=memory_facts())
    assert result['question']==prior['candidate_memory']['question']
    assert result['candidates']==prior['candidate_memory']['candidates']
    assert result['source']==prior['candidate_memory']['source']
    assert result['update_source']==source
    assert result['update_diagnostics'][0]['reason']==reason


def test_compact_preview_keeps_short_summary_with_all_limits_and_whole_counterevidence():
    value=selected_memory()
    value['next_step']=dict(action='Change initialization',reason='Zero initialization is the only observed failure condition')
    memory=research_memory.project(value,**memory_facts(),source={'original':'inputs/history/memory.json'})
    original=dict(summary='An optimizer failure remains conditional.',scientific_result='未确定。'*2000,
        limitations=['Public split only', 'No independent final sample'])
    full=research_memory.preview(original,memory=memory,source={'science':'inputs/history/science.json'})
    result=research_memory.fit_preview(full,max_bytes=4096)
    assert len((json.dumps(result,ensure_ascii=False,indent=2)+'\n').encode())<=4096
    assert result['scientific_summary']==original['summary'] and result['limitations']==original['limitations']
    assert result['current_understanding'] is None and result['omitted_understanding']==1
    assert result['candidates']==memory['candidates'] and result['next_step']==value['next_step']
    assert result['candidates'][0]['evidence'][0]['relation']=='opposes'
    assert result['memory_source']==memory['source']
    oversized=copy.deepcopy(full);oversized['limitations']=['仅在这些条件下。'*1000]
    omitted=research_memory.fit_preview(oversized,max_bytes=4096)
    assert omitted['scientific_summary'] is None and omitted['current_understanding'] is None
    assert omitted['limitations']==[] and omitted['omitted_limitations']==1
    assert omitted['candidates']==memory['candidates']
    result['candidates'][0]['limitations'].append('Later edit')
    result['limitations'].append('Later edit')
    assert full['candidates']==memory['candidates']
    assert full['limitations']==original['limitations']


def test_unknown_candidate_or_reference_stays_in_original_without_becoming_memory():
    value=selected_memory();before=copy.deepcopy(value)
    result=research_memory.project(value,candidates={},references={},source=dict(original='science.json'))
    assert value==before and result['candidates']==[]
    assert result['diagnostics'][0]['reason']=='candidate_original_unavailable'
    result=research_memory.project(value,candidates=memory_facts()['candidates'],references={},source={})
    assert result['diagnostics'][0]['reason']=='evidence_original_unavailable'


def test_consultation_and_new_worker_keep_question_candidate_and_original():
    w=dict(role='W',step=1,research_strategy_version=3)
    prior=lineage.research_navigation({},w,dict(summary='Observed a conditional failure',limitations=[],research_memory=selected_memory()),
        node_path='nodes/001',memory_facts=memory_facts())
    memory=copy.deepcopy(prior['candidate_memory'])
    h=lineage.research_navigation(prior,dict(role='H',step=2,purpose='worker_consultation',research_strategy_version=3),
        dict(summary='Try an alternative representation',limitations=[]),node_path='nodes/002')
    next_w=lineage.research_navigation(h,dict(role='W',step=3,research_strategy_version=3),
        dict(summary='Use returned advice',limitations=[]),node_path='nodes/003')
    assert h['candidate_memory']==next_w['candidate_memory']==memory
    assert next_w['candidate_memory']['source']['source_step']==1


def test_optional_malformed_update_preserves_last_usable_memory():
    prior=dict(candidate_memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'first.json'}))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),dict(research_memory='bad'),
        source={'original':'second.json'},facts=memory_facts())
    assert result['candidates']==prior['candidate_memory']['candidates']
    assert result['source']=={'original':'first.json'}
    assert result['update_diagnostics'][0]['reason']=='invalid_memory_shape'


@pytest.mark.parametrize('update',[
    dict(question=123,candidates=[]),
    dict(question='Current question',candidates=[],unexpected=True),
])
def test_invalid_empty_memory_update_cannot_clear_previous_candidates(update):
    prior=dict(candidate_memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'first.json'}))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source={'original':'second.json'},facts=memory_facts())
    assert result['candidates']==prior['candidate_memory']['candidates']
    assert result['source']=={'original':'first.json'}
    assert result['update_diagnostics'][0]['reason']=='invalid_memory_shape'


def test_valid_explicit_empty_update_can_clear_previous_candidates():
    prior=dict(candidate_memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'first.json'}))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Reconsider prior candidates',candidates=[])),
        source={'original':'second.json'},facts=memory_facts())
    assert result['candidates']==[] and result['diagnostics']==[]
    assert result['source']=={'original':'second.json'}


def test_legacy_partial_candidate_update_still_keeps_its_valid_new_entries():
    prior=dict(candidate_memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'first.json'}))
    value=selected_memory();value['candidates'][0]['open_question']='A new authored question'
    value['candidates'].append(dict(value['candidates'][0],candidate='unavailable-candidate'))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=value),source={'original':'second.json'},facts=memory_facts())
    assert result['candidates'][0]['open_question']=='A new authored question'
    assert result['source']=={'original':'second.json'}
    assert result['diagnostics'][0]['reason']=='candidate_original_unavailable'


def test_same_worker_live_declaration_enters_existing_table_without_call_or_h_parent():
    origin=dict(goal_id='goal',settings_ref={'path':'/instance/settings.json'})
    source={'path':'/instance/experiments/001/research/000001.json'}
    row=dict(mechanism_ref='w001.initial',question='What structure can initial exploration reveal?',label='Initial exploration',
        status='active',exploration=True,revision=1,source_step=1,source_role='W',source_ref=source,original_ref=source,predecessors=[])
    delta=accepted_search._Delta(accepted_search.empty(),lambda key:None)
    accepted_search._live_mechanisms(delta,dict(role='W',step=1,research_strategy_version=3),
        dict(research_state=dict(mechanisms={'w001.initial':row})),origin=origin,initial_calls=1)
    fact=delta.summary['table']['mechanisms']['w001.initial']
    assert fact['research_binding']['question']==row['question']
    assert fact['source_ref']==source and fact['exploration'] is True
    assert fact['accepted_calls']==0 and delta.summary['mechanism_count']==1
    retired=dict(row,status='retired',revision=2)
    accepted_search._live_mechanisms(delta,dict(role='W',step=1,research_strategy_version=3),
        dict(research_state=dict(mechanisms={'w001.initial':retired})),origin=origin,initial_calls=1)
    assert fact['status']=='waived' and fact['research_binding']['revision']==2
    accepted_search._live_mechanisms(delta,dict(role='W',step=3,research_strategy_version=3),
        dict(research_state=dict(mechanisms={'w001.initial':retired})),origin=origin,initial_calls=1)
    assert fact['status']=='waived' and fact['source_step']==1
    assert delta.summary['mechanism_count']==1


@pytest.fixture
def constant_prefix_memory_job(tmp_path):
    """Use actual sealed nodes and the production prefix-only task binding."""
    from test_history_handoff import finish
    from test_scientific_guidance import prepare
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='handoff')
    first=accepted_prefix.current(root)
    original='inputs/history/'+str(Path(first['tip']['navigation']['path']).parent/'scientific-original.json')
    finish(root,2,'W',[1],stage_intent='handoff')
    job=c.build_job(root,3,'W',[2])
    assert 'files' not in job['history']
    assert job['history']['prefix']==accepted_prefix.current(root)
    return root,job,original


def test_prefix_only_binding_resolves_exact_historical_originals_without_science_reads(constant_prefix_memory_job,monkeypatch):
    root,job,original=constant_prefix_memory_job
    value=selected_memory()
    value['candidates'][0]['evidence']=[dict(ref=original,relation='opposes',note='Failure holds only for this initialization')]
    foreign=original.replace('/nodes/','/nodes/foreign-',1)
    future=original.replace('/001/','/999/')
    value['candidates'][0]['evidence'].extend([
        dict(ref=foreign,relation='unknown',note='Wrong origin'),
        dict(ref=future,relation='unknown',note='Not in this prefix'),
        dict(ref=original.replace('scientific-original.json','private.json'),relation='unknown',note='Not a public original')])
    read=c.read
    def metadata_only(path):
        assert Path(path).name not in {'science.json','scientific-original.json'}
        return read(path)
    monkeypatch.setattr(c,'read',metadata_only)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None)
    assert facts['references'].get(original)==original
    assert foreign not in facts['references'] and future not in facts['references']
    assert original.replace('scientific-original.json','private.json') not in facts['references']


def test_new_worker_has_compact_research_preview_with_readable_exact_original(constant_prefix_memory_job,monkeypatch):
    root,job,_=constant_prefix_memory_job
    preview=job['history']['view']['research_preview']
    assert preview['scientific_summary'] is not None
    assert preview['source']['source_step']==2 and preview['source']['source_role']=='W'
    assert len((json.dumps(job['history']['view'],ensure_ascii=False,indent=2)+'\n').encode())<=history.MAX_HANDOFF_PREVIEW_BYTES
    navigation={key:value for key,value in job['history']['view'].items() if key!='research_preview'}
    assert len((json.dumps(navigation,ensure_ascii=False,indent=2)+'\n').encode())<=history.MAX_BRIEF_BYTES
    # Prefix publication supplies a science-readable alias to this exact
    # original; the existing binding already loaded its node, not its science.
    mounted=accepted_prefix.visibility(root,job['history']['prefix'])/preview['source']['original'].removeprefix('inputs/history/')
    assert c.regular(mounted).read_bytes()
    read=c.read
    def metadata_only(path):
        assert Path(path).name not in {'science.json','scientific-original.json','research.json'}
        return read(path)
    monkeypatch.setattr(c,'read',metadata_only)
    from scidiscovery.research_loop import accepted_budget
    base=c.settings(root);head=accepted_budget.load(root,base=base)
    binding,_=lineage.bind_from_facts(root,3,'W',job['handoff_protocol'],base=base,head=head,
        policy=c.settings_for_job(root,job,base=base,head=head),selection_protocol=job.get('selection_protocol',0))
    assert binding['view']['research_preview']==preview


def test_revising_prior_memory_reuses_exact_bound_evidence_without_reloading_nodes(constant_prefix_memory_job,monkeypatch):
    root,job,original=constant_prefix_memory_job
    value=selected_memory()
    value['candidates'][0]['evidence']=[dict(ref=original,relation='opposes',note='Only failed at zero initialization')]
    initial=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None)
    # The selected identity is fixture scientific data; evidence availability
    # comes from the real prefix binder and accepted membership above.
    identity=value['candidates'][0]['candidate']
    initial['candidates'][research_memory._identity(identity)]=identity
    prior=dict(candidate_memory=research_memory.project(value,**initial,source=dict(original=original)))
    changed=copy.deepcopy(value);changed['candidates'][0]['open_question']='Would a different initializer avoid the failure?'
    def no_reload(*args,**kwargs):raise AssertionError('Previously bound memory must reuse its produced facts')
    monkeypatch.setattr(accepted_prefix,'member',no_reload)
    monkeypatch.setattr(accepted_prefix,'candidate',no_reload)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=changed),dict(materials=[]),None,prior=prior)
    updated=research_memory.project(changed,**facts,source=dict(original='new-science.json'))
    assert updated['diagnostics']==[]
    assert updated['candidates'][0]['open_question']==changed['candidates'][0]['open_question']
    assert updated['candidates'][0]['evidence']==prior['candidate_memory']['candidates'][0]['evidence']
