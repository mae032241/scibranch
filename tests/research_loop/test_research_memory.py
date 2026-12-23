"""W-selected memory retains conditional evidence and exact provenance."""
import copy
import json
from pathlib import Path
from unittest.mock import patch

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


@pytest.mark.parametrize('question,criterion', [
    ('Does the optimizer fail before evaluating the candidate?', 'A pre-evaluation error changes implementation work'),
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


@pytest.mark.parametrize('collections,next_step', [
    ({}, None),
    (dict(candidates=[], clues=[]), dict(action='Read retained residuals', reason='Distinguish the main error source')),
])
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


def test_cli_memo_delta_keeps_bound_rows_scalar_origins_and_compact_round_trip():
    value=selected_memory()
    value['next_step']=dict(action='Inspect residuals',reason='Keep the earlier next step')
    evidence=copy.deepcopy(value['candidates'][0]['evidence'])
    value['clues']=[dict(observed_fact='An earlier observation',evidence=evidence),
        dict(limited_negative='Only zero initialization failed',applicability='This optimizer',evidence=evidence)]
    old_source=dict(source_step=1,source_role='W',science='inputs/history/nodes/goal/001/science.json',
        original='inputs/history/nodes/goal/001/scientific-original.json')
    previous=research_memory.project(value,**memory_facts(),source=old_source)
    before=copy.deepcopy(previous)
    delta=dict(question='',clues=[dict(observed_fact='A new observation',evidence=evidence)])
    job=dict(step=2,role='W',research_strategy_version=3)
    retained=lineage.retained_research_memory(dict(candidate_memory=previous),job,dict(research_memory=delta),
        node_path='nodes/goal/002',memory_facts=memory_facts(),memo_page='memo-memory.json')
    assert previous==before
    assert retained['candidates']==previous['candidates']
    assert retained['clues'][0]==previous['clues'][0]
    assert retained['clues'][1]['source']==dict(retained['source'],pointer='/research_memory/clues/0')
    assert retained['clues'][1]['source']['original'].endswith('/002/memo-memory.json')
    assert retained['question']==value['question'] and retained['next_step']==value['next_step']
    assert retained['question_source']==dict(old_source,pointer='/research_memory/question')
    assert retained['next_step_source']==dict(old_source,pointer='/research_memory/next_step')
    assert retained['retained_negatives']==[previous['clues'][1]]
    assert research_memory.expand(research_memory.compact(retained))==retained
    preview=research_memory.preview({},memory=retained,source=retained['source'])
    assert preview['question_source']==retained['question_source']
    assert preview['next_step_source']==retained['next_step_source']

    # Repeating a complete memo unit does not accumulate duplicate history or
    # change the first bound row's origin. Empty CLI deltas cannot clear it.
    repeated=lineage.retained_research_memory(dict(candidate_memory=retained),dict(job,step=3),
        dict(research_memory=delta),node_path='nodes/goal/003',memory_facts=memory_facts(),memo_page='memo-memory.json')
    assert repeated['clues']==retained['clues']
    assert repeated['candidates']==retained['candidates']
    assert repeated['retained_negatives']==retained['retained_negatives']
    assert repeated['question_source']==retained['question_source']
    assert 'candidate_memory' not in repeated
    empty=lineage.retained_research_memory(dict(candidate_memory=repeated),dict(job,step=4),
        dict(research_memory=dict(question='',clues=[])),node_path='nodes/goal/004',
        memory_facts=memory_facts(),memo_page='memo-memory.json')
    assert empty['clues']==repeated['clues'] and empty['retained_negatives']==repeated['retained_negatives']

    # An explicitly authored JSON snapshot retains its replacement semantics.
    cleared=lineage.retained_research_memory(dict(candidate_memory=empty),dict(job,step=5),
        dict(research_memory=dict(question='',clues=[])),node_path='nodes/goal/005',memory_facts=memory_facts())
    assert cleared['candidates']==cleared['clues']==[]
    assert 'retained_negatives' not in cleared
    assert 'question_source' not in cleared and 'next_step_source' not in cleared
    assert research_memory.retain(dict(candidate_memory=empty),job,{},source={},facts=None)==empty


def test_cli_memo_delta_uses_new_scalar_origins_and_existing_negative_limit():
    value=selected_memory();evidence=copy.deepcopy(value['candidates'][0]['evidence'])
    previous=research_memory.project(value,**memory_facts(),source={'original':'old.json'})
    previous['retained_negatives']=[dict(limited_negative=f'Limited negative {index}',
        applicability='One tested scope',evidence=evidence,
        source=dict(original='old.json',pointer=f'/research_memory/clues/{index}'))
        for index in range(research_memory.MAX_RETAINED_NEGATIVES+3)]
    delta=dict(question='An explicit new question',clues=[],
        next_step=dict(action='Compare',reason='New authored next step'))
    source={'original':'memo-memory.json'}
    retained=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=delta),source=source,facts=memory_facts(),memo_delta=True)
    assert retained['question']==delta['question'] and retained['next_step']==delta['next_step']
    assert retained['question_source']==dict(source,pointer='/research_memory/question')
    assert retained['next_step_source']==dict(source,pointer='/research_memory/next_step')
    assert len(retained['retained_negatives'])==research_memory.MAX_RETAINED_NEGATIVES
    assert retained['omitted_retained_negatives']==3
    assert retained['candidates']==previous['candidates']


@pytest.mark.parametrize('optional,reason', [
    (dict(clues=None), 'invalid_memory_shape'),
    (dict(next_step=dict(action='Read residuals')), 'invalid_next_step_shape'),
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


def _retained_negative(index, *, historical=False):
    row=dict(limited_negative=f'Conditional failure {index:03d}',applicability='Only this public split',
        evidence=[dict(ref='inputs/history/observation.json',relation='opposes',note='Retained observation')],
        source=dict(source_step=index,source_role='W',
            original=f'inputs/history/nodes/goal/{index:03d}/scientific-original.json',
            pointer='/research_memory/clues/0'))
    if historical:
        row['superseded_by']=dict(source_step=99,source_role='W',
            original='inputs/history/nodes/goal/099/scientific-original.json',pointer=f'/research_memory/clues/{index}')
    return row


def _preview_bytes(value):
    return len((json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode())


@pytest.mark.parametrize('selected,prior_omitted', [([3],5), ([1,3],None), ([0,1,2,3],5)])
def test_preview_retains_active_then_newest_negatives_in_source_order(selected,prior_omitted):
    negatives=[_retained_negative(index,historical=index%2==0) for index in range(4)]
    memory=dict(source={},retained_negatives=negatives,omitted_retained_negatives=prior_omitted)
    full=research_memory.preview({},memory=memory,source={});before=copy.deepcopy(full)
    expected=research_memory.with_preview_rows(full,[('retained_negative',negatives[index]) for index in selected])
    result=research_memory.fit_preview(full,max_bytes=_preview_bytes(expected))
    assert result==expected
    assert result['retained_negatives']==[negatives[index] for index in selected]
    assert result['omitted_retained_negatives']==(prior_omitted+4-len(selected) if prior_omitted is not None else None)
    assert full==before


def test_preview_skips_oversized_active_negative_before_fitting_older_claim():
    negatives=[_retained_negative(0,historical=True),_retained_negative(1),_retained_negative(2)]
    negatives[2]['evidence'][0]['note']='Large indivisible authored explanation. '*1000
    full=research_memory.preview({},memory=dict(source={},retained_negatives=negatives),source={})
    expected=research_memory.with_preview_rows(full,[('retained_negative',negatives[1])])
    result=research_memory.fit_preview(full,max_bytes=_preview_bytes(expected))
    assert result==expected
    assert result['omitted_retained_negatives']==2


def test_negative_preview_priority_preserves_other_field_priorities_and_complete_links():
    value=selected_memory()
    value['next_step']=dict(action='Change initialization',reason='The prior failure was conditional')
    value['clues']=[dict(observed_fact='An authored observation',evidence=value['candidates'][0]['evidence'])]
    memory=research_memory.project(value,**memory_facts(),source={'original':'inputs/history/memory.json'})
    memory['retained_negatives']=[_retained_negative(0,historical=True),_retained_negative(1),_retained_negative(2)]
    full=research_memory.preview(dict(summary='Short result',scientific_result='Long understanding. '*1000,
        limitations=['Only this public split']),memory=memory,source={})
    selected=[(kind,row) for kind,row in research_memory.preview_rows(full)
        if kind not in ('retained_negative','understanding')]
    selected.append(('retained_negative',memory['retained_negatives'][2]))
    expected=research_memory.with_preview_rows(full,selected)
    result=research_memory.fit_preview(full,max_bytes=_preview_bytes(expected))
    assert result==expected
    assert result['candidates']==memory['candidates'] and result['clues']==memory['clues']
    assert result['next_step']==value['next_step'] and result['limitations']==full['limitations']
    assert result['omitted_understanding']==1 and result['omitted_retained_negatives']==2


@pytest.mark.parametrize('prior_omitted',[4,None])
def test_carry_cap_keeps_all_active_negatives_when_oldest_claim_is_corrected(prior_omitted):
    negatives=[_retained_negative(index) for index in range(17)]
    previous=dict(source={},question='Prior question',candidates=[],clues=negatives,diagnostics=[],
        omitted_retained_negatives=prior_omitted)
    target={key:negatives[0]['source'][key] for key in ('original','pointer')}
    correction=dict(observed_fact='The oldest negative was conditional on a corrected implementation',
        supersedes=target,evidence=negatives[0]['evidence'])
    source=dict(source_step=18,source_role='W',original='inputs/history/nodes/goal/018/scientific-original.json')
    before=copy.deepcopy(previous)
    result=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Retain active failures',clues=[correction])),source=source,facts=memory_facts())
    assert result['diagnostics']==[] and result['retained_negatives']==negatives[1:]
    assert result['clues']==[dict(correction,source=dict(source,pointer='/research_memory/clues/0'))]
    assert result['omitted_retained_negatives']==(prior_omitted+1 if prior_omitted is not None else None)
    assert previous==before


@pytest.mark.parametrize('active_count',[0,12,20])
def test_carry_cap_uses_remaining_slots_for_newest_history_in_source_order(active_count):
    # Interleaving models corrections of older negatives across later snapshots.
    negatives=[_retained_negative(index,historical=(index*7)%20>=active_count) for index in range(20)]
    previous=dict(source={},question='Prior question',candidates=[],clues=[],retained_negatives=negatives,
        omitted_retained_negatives=3)
    active=[index for index,row in enumerate(negatives) if 'superseded_by' not in row]
    historical=[index for index,row in enumerate(negatives) if 'superseded_by' in row]
    selected=set((list(reversed(active))+list(reversed(historical)))[:16])
    result=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Keep remaining conditional failures')),source={},facts=memory_facts())
    assert result['retained_negatives']==[row for index,row in enumerate(negatives) if index in selected]
    assert result['omitted_retained_negatives']==7
    assert research_memory.expand(research_memory.compact(result))==result


def test_preview_derives_optional_summary_with_limits_for_short_successor_and_checkpoint():
    science=dict(scientific_result='The initialization effect remains conditional. '+
        'Further analysis of the retained observations. '*300,
        limitations=['Only zero initialization was observed', 'No independent sample'])
    before=copy.deepcopy(science)
    preview=research_memory.preview(science,memory={},source={'science':'science-output.json'})
    assert preview['scientific_summary']=='The initialization effect remains conditional.'
    assert preview['current_understanding']==science['scientific_result']
    assert preview['limitations']==science['limitations']
    short=c._short_research_preview(preview)
    assert short['scientific_summary']==preview['scientific_summary']
    assert short['limitations']==science['limitations']
    assert short['current_understanding'] is None and short['omitted_understanding']==1
    retained=dict(preview,scientific_summary=None)
    assert c._short_research_preview(retained)==short
    assert retained['scientific_summary'] is None
    checkpoint=research_memory.fit_preview(preview,max_bytes=4096)
    assert checkpoint['scientific_summary']==preview['scientific_summary']
    assert checkpoint['limitations']==science['limitations']
    assert science==before


@pytest.mark.parametrize('summary',['',None])
def test_preview_preserves_explicit_blank_summary(summary):
    science=dict(summary=summary,scientific_result='The authored understanding remains available.',limitations=['A limit'])
    preview=research_memory.preview(science,memory={},source={})
    assert preview['scientific_summary']==summary
    assert preview['current_understanding']==science['scientific_result']
    assert preview['limitations']==science['limitations']


def test_unknown_candidate_or_reference_stays_in_original_without_becoming_memory():
    value=selected_memory();before=copy.deepcopy(value)
    result=research_memory.project(value,candidates={},references={},source=dict(original='science.json'))
    assert value==before and result['candidates']==[]
    assert result['diagnostics'][0]['reason']=='candidate_original_unavailable'
    result=research_memory.project(value,candidates=memory_facts()['candidates'],references={},source={})
    assert result['diagnostics']==[
        dict(pointer='/research_memory/candidates/0/evidence/0/ref',reason='evidence_original_unavailable')]


def test_memo_diagnostics_locate_each_unbound_ref_without_projecting_the_partial_claim():
    reference='inputs/history/observation.json'
    value=artifact_memory(reference,'/private/token.txt',reference,'artifacts/missing.txt')
    sibling=dict(observed_fact='Independent observation',evidence=selected_memory()['candidates'][0]['evidence'])
    value['clues'].append(sibling)
    before=copy.deepcopy(value)
    source=dict(original='inputs/history/nodes/goal/002/memo-memory.json')
    retained=research_memory.retain({},dict(role='W'),dict(research_memory=value),
        source=source,facts=memory_facts(),memo_delta=True)
    assert value==before
    assert retained['clues']==[dict(sibling,source=dict(source,pointer='/research_memory/clues/1'))]
    diagnostics=[dict(pointer=f'/research_memory/clues/0/evidence/{index}/ref',
        reason='evidence_original_unavailable') for index in (1,3)]
    assert retained['diagnostics']==diagnostics
    compact=research_memory.compact(retained)
    assert research_memory.expand(compact)==retained
    preview=research_memory.preview({},memory=compact,source=source)
    assert preview['memory_source']==source and preview['diagnostics']==diagnostics
    assert 'token.txt' not in json.dumps(preview) and 'missing.txt' not in json.dumps(preview)
    handoff=research_memory.fit_preview(preview,max_bytes=4096)
    assert handoff['diagnostics']==diagnostics[:1] and handoff['omitted_diagnostics']==1
    assert handoff['clues']==retained['clues']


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


@pytest.mark.parametrize('role,purpose',[('W',None),('H','worker_consultation'),('A','worker_consultation'),('A',None),('E',None)])
def test_research_publication_keeps_one_complete_memory_and_removes_legacy_duplicates(monkeypatch,role,purpose):
    value=selected_memory()
    value['clues']=[dict(observed_fact='A retained residual differs only under zero initialization',
        applicability='The public split',limited_negative='This does not reject the optimizer',
        evidence=value['candidates'][0]['evidence'])]
    memory=research_memory.project(value,**memory_facts(),source=dict(original='old-science.json'))
    science=dict(summary='The failure is conditional.',scientific_result='Full understanding.',limitations=['Public split only'])
    prior=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),science,
        node_path='nodes/001',retained_memory=memory)
    legacy=research_memory.preview(science,memory=memory,source=prior['current_author'])
    prior['latest_w']['handoff']=legacy
    prior['direction_supervision']=dict(recent_rounds=[dict(round_id='old-round')])
    prior['research_notes']=dict(notes=[dict(text='A duplicate authored note')])
    before=copy.deepcopy(prior)
    def no_reads(*args,**kwargs):raise AssertionError('Public memory projection must use produced facts')
    monkeypatch.setattr(c,'read',no_reads)
    monkeypatch.setattr(c,'regular',no_reads)
    navigation=lineage.research_navigation(prior,dict(role=role,purpose=purpose,step=2,research_strategy_version=3),
        science,node_path='nodes/002')
    assert research_memory.expand(navigation['candidate_memory'])==memory
    assert 'direction_supervision' not in navigation and 'research_notes' not in navigation
    assert 'unresolved_questions' not in navigation
    assert all('handoff' not in row for key,row in navigation.items() if key.startswith('latest_') and row is not None)
    assert navigation['latest_w']['original']==f'inputs/history/nodes/{2 if role=="W" else 1:03d}/scientific-original.json'
    compact=(json.dumps(navigation,ensure_ascii=False,indent=2)+'\n').encode()
    duplicated=copy.deepcopy(navigation)
    duplicated['latest_w']['handoff']=legacy
    old=(json.dumps(duplicated,ensure_ascii=False,indent=2)+'\n').encode()
    assert len(old)-len(compact)>len(json.dumps(memory,ensure_ascii=False).encode())
    assert compact.count(value['clues'][0]['limited_negative'].encode())==1
    assert prior==before


def test_research_preview_uses_whole_accepted_limits_and_counts_every_omitted_unit(monkeypatch):
    memory=research_memory.project(selected_memory(),**memory_facts(),source=dict(original='memory.json'))
    memory['diagnostics']=[dict(pointer='/research_memory/candidates/1',reason='candidate_original_unavailable')]
    memory['update_source']=dict(original='rejected-update.json')
    # Frozen snapshots retain the old row-level pointer without rebinding.
    memory['update_diagnostics']=[dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable')]
    science=dict(scientific_result='The initialization effect remains conditional. '+('Further observations. '*200),
        limitations=['A caveat too long for an excerpt. '*20,'Public split only','No independent sample','No causal proof'])
    navigation=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),science,
        node_path='nodes/001',retained_memory=memory)
    before=copy.deepcopy(navigation)
    def no_reads(*args,**kwargs):raise AssertionError('Preview must use the accepted excerpt and memory')
    monkeypatch.setattr(c,'read',no_reads)
    monkeypatch.setattr(c,'regular',no_reads)
    preview=lineage.research_preview(navigation)
    assert preview['scientific_summary']==c.result_summary(science)
    assert preview['limitations']==['Public split only','No independent sample']
    assert preview['omitted_limitations']==2
    assert preview['current_understanding'] is None and preview['omitted_understanding']==1
    assert preview['source']==navigation['current_author']
    assert preview['memory_source']==memory['source']
    assert preview['diagnostics']==memory['diagnostics']
    assert preview['update_source']==memory['update_source']
    assert preview['update_diagnostics']==memory['update_diagnostics']
    assert preview['candidates']==memory['candidates']
    short=c._short_research_preview(preview)
    assert short['scientific_summary']==preview['scientific_summary']
    assert short['limitations']==preview['limitations'] and short['omitted_limitations']==2
    assert short['omitted_candidates']==len(memory['candidates'])
    assert navigation==before


def test_research_preview_preserves_legacy_inline_handoff_and_omits_uncertain_clipped_limits():
    memory=research_memory.project(selected_memory(),**memory_facts(),source=dict(original='memory.json'))
    science=dict(summary='A complete authored summary.',scientific_result='Complete understanding.',limitations=['A full caveat'])
    navigation=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),science,
        node_path='nodes/001',retained_memory=memory)
    legacy=research_memory.preview(science,memory=memory,source=navigation['current_author'])
    navigation['latest_w']['handoff']=copy.deepcopy(legacy)
    before=copy.deepcopy(navigation)
    assert lineage.research_preview(navigation)==legacy
    assert navigation==before
    del navigation['latest_w']['handoff']
    navigation['latest_w'].update(limitations=['An uncertain clipped caveat'],
        limitations_truncated=True,limitations_omitted_count=2)
    preview=lineage.research_preview(navigation)
    assert preview['scientific_summary']==science['summary']
    assert preview['limitations']==[] and preview['omitted_limitations']==3
    assert preview['candidates']==memory['candidates']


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
    # original; the binding can read the accepted sidecar without reopening
    # the scientific payload or earlier research records.
    mounted=accepted_prefix.visibility(root,job['history']['prefix'])/preview['source']['original'].removeprefix('inputs/history/')
    assert c.regular(mounted).read_bytes()
    read=c.read;research_reads=[]
    def metadata_only(path):
        assert Path(path).name not in {'science.json','scientific-original.json'}
        if Path(path).name=='research.json':research_reads.append(Path(path))
        return read(path)
    monkeypatch.setattr(c,'read',metadata_only)
    from scidiscovery.research_loop import accepted_budget
    base=c.settings(root);head=accepted_budget.load(root,base=base)
    binding,_=lineage.bind_from_facts(root,3,'W',job['handoff_protocol'],base=base,head=head,
        policy=c.settings_for_job(root,job,base=base,head=head),selection_protocol=job.get('selection_protocol',0))
    assert binding['view']['research_preview']==preview
    assert research_reads==[accepted_prefix.visibility(root,job['history']['prefix'])/
        Path(job['history']['prefix']['tip']['navigation']['path']).with_name('research.json')]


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


def finish_memory(root, step, parents, memory, *, files=None,preserve_native_intent=False,selection=None):
    """Submit synthetic W science through real inventory, seal and publication."""
    from test_history_handoff import finish
    write=c.write
    def authored(path,value):
        if path.name=='science-output.json':value=dict(value,research_memory=copy.deepcopy(memory))
        return write(path,value)
    with patch.object(c,'write',authored):
        return finish(root,step,'W',parents,stage_intent='handoff',files=files,selection=selection,
            preserve_native_intent=preserve_native_intent)


def artifact_memory(*references):
    return dict(question='Which retained residual changes the next experiment?',clues=[dict(
        observed_fact='The two residuals disagree under the current initialization',
        applicability='The synthetic public split only',limited_negative='No general optimizer failure is established',
        evidence=[dict(ref=ref,relation='supports' if index==0 else 'opposes',
            note='Keep the exact residual and its condition') for index,ref in enumerate(references)])])


def public_candidate_memory(root,job,view):
    """Follow the Worker's research index to the complete accepted snapshot."""
    public=accepted_prefix.visibility(root,job['history']['prefix'])
    index=view['lineage']['indexes']['research']
    assert index.startswith('inputs/history/')
    return accepted_prefix.navigation(root,job['history']['prefix'])['research']['candidate_memory']


def assert_compact_memory_preview(preview,memory):
    assert preview['question']==memory['question']
    assert preview['memory_source']==memory['source']
    assert preview['source']['original'].startswith('inputs/history/')
    assert 'candidates' not in preview and 'clues' not in preview
    assert preview.get('omitted_candidates',0)==len(memory['candidates'])
    assert preview.get('omitted_clues',0)==len(memory['clues'])


def test_artifact_memory_reaches_successor_from_current_and_historical_public_inventory(tmp_path,monkeypatch):
    from test_scientific_guidance import prepare
    root=prepare(tmp_path,None,research_strategy_version=3)
    authored=artifact_memory('artifacts/a/residual.txt','W001-I002',
        'inputs/parents/001/artifacts/a/residual.txt','experiments/fixture/artifacts/trace.txt',
        'artifacts/experiments/fixture/artifacts/trace.txt')
    _,work,record=finish_memory(root,1,[],authored,files={
        'a/residual.txt':'positive residual\n','b/residual.txt':'opposing residual\n',
        'c/unselected.txt':'another retained observation\n',
        'experiments/fixture/artifacts/trace.txt':'declared experiment trace\n'})
    frozen={path:path.read_bytes() for path in (record/'science-output.json',record/'result-identity.json',
        work/'science-task.json',work/'artifacts/a/residual.txt',work/'artifacts/b/residual.txt')}
    prefix=accepted_prefix.current(root);node=accepted_prefix.navigation(root,prefix)
    assert [row['label'] for row in node['implementations']][:2]==['residual.txt','residual.txt']
    base='inputs/history/'+str(Path(prefix['tip']['navigation']['path']).parent)+'/'
    experiment=base+'artifacts/experiments/fixture/artifacts/trace.txt'
    canonical=[base+'artifacts/a/residual.txt',base+'artifacts/b/residual.txt',base+'artifacts/a/residual.txt',
        experiment,experiment]
    job=c.build_job(root,2,'W',[1])
    view=c.read(c.workspace(root,2)/'science-task.json')
    retained=public_candidate_memory(root,job,view)
    assert_compact_memory_preview(view['lineage']['research_preview'],retained)
    clue=retained['clues'][0]
    assert [row['ref'] for row in clue['evidence']]==canonical
    assert [row['relation'] for row in clue['evidence']]==['supports','opposes','opposes','opposes','opposes']
    assert clue['limited_negative']==authored['clues'][0]['limited_negative']
    for reference,expected in zip(canonical,[b'positive residual\n',b'opposing residual\n',b'positive residual\n',
            b'declared experiment trace\n',b'declared experiment trace\n']):
        alias=accepted_prefix.visibility(root,prefix)/reference.removeprefix('inputs/history/')
        assert alias.read_bytes()==expected
    # The next W can select a historical artifact that was not in its prior
    # memory, using only exact membership and the already-published inventory.
    historical=artifact_memory(base+'artifacts/c/unselected.txt','W001-I001')
    produce=accepted_prefix._research_memory_facts
    reads=[]
    def metadata_facts(*args,**kwargs):
        read=c.read
        def metadata_only(path):
            assert Path(path).name not in {'science.json','scientific-original.json','result-identity.json'}
            reads.append(Path(path))
            return read(path)
        with patch.object(c,'read',metadata_only):return produce(*args,**kwargs)
    monkeypatch.setattr(accepted_prefix,'_research_memory_facts',metadata_facts)
    finish_memory(root,2,[1],historical)
    third=c.build_job(root,3,'W',[2])
    view=c.science_view(third,root)
    retained=public_candidate_memory(root,third,view)
    assert_compact_memory_preview(view['lineage']['research_preview'],retained)
    assert [row['ref'] for row in retained['clues'][0]['evidence']]==[base+'artifacts/c/unselected.txt',canonical[0]]
    assert sum(path.name=='index.json' for path in reads)==0
    assert retained['clues'][0]['source']['source_step']==2
    assert all(path.read_bytes()==original for path,original in frozen.items())
    assert c.read(record/'science-output.json')['research_memory']==authored


@pytest.fixture
def assigned_artifact_memory_job(tmp_path):
    from test_scientific_guidance import prepare
    root=prepare(tmp_path,None,research_strategy_version=3)
    _,work,record=finish_memory(root,1,[],artifact_memory('artifacts/a/residual.txt','artifacts/b/residual.txt'),
        files={'a/residual.txt':'support\n','b/residual.txt':'counterevidence\n'})
    job=c.build_job(root,2,'W',[1])
    node=accepted_prefix.member(root,job['history']['prefix'],1)
    public='inputs/history/'+str(Path(node['navigation']['path']).parent)+'/'
    parents=[f'inputs/parents/001/artifacts/{name}/residual.txt' for name in ('a','b')]
    return root,job,work,record,public,parents


def test_assigned_parent_aliases_publish_stable_history_evidence_after_assignment_changes(assigned_artifact_memory_job):
    root,job,work,record,public,parents=assigned_artifact_memory_job
    authored=artifact_memory(*parents)
    finish_memory(root,2,[1],authored,selection=[])
    successor=c.build_job(root,3,'W',[2])
    assert not set(parents)&{row['path'] for row in successor['direct_materials']}
    view=c.science_view(successor,root)
    preview=view['lineage']['research_preview']
    retained=public_candidate_memory(root,successor,view)
    assert_compact_memory_preview(preview,retained)
    expected=[public+path.removeprefix('inputs/parents/001/') for path in parents]
    assert [row['ref'] for row in retained['clues'][0]['evidence']]==expected
    assert [row['relation'] for row in retained['clues'][0]['evidence']]==['supports','opposes']
    for reference,original in zip(expected,[work/'artifacts/a/residual.txt',work/'artifacts/b/residual.txt']):
        alias=accepted_prefix.visibility(root,successor['history']['prefix'])/reference.removeprefix('inputs/history/')
        assert alias.read_bytes()==original.read_bytes()
    # The published history alias remains available. A new authored claim may
    # not borrow the previous task's now-unassigned parents alias instead.
    update=artifact_memory(parents[0],expected[1])
    before=copy.deepcopy(preview)
    prior=accepted_prefix.navigation(root,successor['history']['prefix'])['research']
    facts=accepted_prefix._research_memory_facts(root,successor['history']['prefix'],successor,
        dict(research_memory=update),dict(materials=[]),None,prior=prior)
    assert parents[0] not in facts['references'] and facts['references'][expected[1]]==expected[1]
    assert research_memory.project(update,**facts,source={})['diagnostics']==[
        dict(pointer='/research_memory/clues/0/evidence/0/ref',reason='evidence_original_unavailable')]
    assert c.science_view(successor,root)['lineage']['research_preview']==before


def test_unassigned_parent_is_rejected_while_same_published_history_is_accepted(assigned_artifact_memory_job,monkeypatch):
    root,job,_,_,public,parents=assigned_artifact_memory_job
    unassigned=dict(job,direct_materials=[],material_refs=[],
        direct_refs=[*job['direct_refs'],dict(path=parents[0])],
        history=dict(job['history'],files=[dict(path=parents[0])]))
    history_ref=public+'artifacts/a/residual.txt'
    value=artifact_memory(parents[0],history_ref)
    read=c.read;reads=[]
    def metadata_only(path):
        assert Path(path).name not in {'science.json','scientific-original.json','result-identity.json'}
        reads.append(Path(path))
        return read(path)
    monkeypatch.setattr(c,'read',metadata_only)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],unassigned,
        dict(research_memory=value),dict(materials=[]),None)
    assert parents[0] not in facts['references'] and facts['references'][history_ref]==history_ref
    assert sum(path.name=='index.json' for path in reads)==0
    rejected=research_memory.project(value,**facts,source={})
    assert rejected['clues']==[] and rejected['diagnostics']==[
        dict(pointer='/research_memory/clues/0/evidence/0/ref',reason='evidence_original_unavailable')]
    accepted=research_memory.project(artifact_memory(history_ref),**facts,source={})
    assert accepted['diagnostics']==[] and accepted['clues'][0]['evidence'][0]['ref']==history_ref


def test_assigned_legacy_inventory_keeps_exact_support_and_counterevidence_without_science_reads(
        assigned_artifact_memory_job,monkeypatch):
    root,job,work,record,public,parents=assigned_artifact_memory_job
    prefix=job['history']['prefix']
    index=accepted_prefix.visibility(root,prefix)/public.removeprefix('inputs/history/')/'index.json'
    originals={path:path.read_bytes() for path in (index,record/'science-output.json',record/'result-identity.json',
        work/'artifacts/a/residual.txt',work/'artifacts/b/residual.txt')}
    accepted=accepted_prefix.member(root,prefix,1)
    inventory=accepted['navigation_facts']['implementations']
    member_path=accepted_prefix._member_path(root,prefix,accepted['origin_identity'],1)
    read=c.read;legacy_reads=[]
    def legacy_metadata(path):
        assert Path(path).name not in {'science.json','scientific-original.json','result-identity.json'}
        value=read(path)
        if Path(path)==member_path:
            value={key:entry for key,entry in value.items() if key!='navigation_facts'}
        if Path(path)==index:
            # Simulate the immutable older publication's label-only view. Its
            # actual frozen bytes and exact assigned producer list stay intact.
            value=dict(value,implementations=[{key:row[key] for key in ('id','label')}
                for row in inventory])
            assert accepted_prefix.implementation_files(value)==[]
            legacy_reads.append(value)
        return value
    monkeypatch.setattr(c,'read',legacy_metadata)
    value=artifact_memory(*parents)
    facts=accepted_prefix._research_memory_facts(root,prefix,job,dict(research_memory=value),dict(materials=[]),None)
    assert len(legacy_reads)==1
    assert {ref:facts['references'][ref] for ref in parents}=={ref:ref for ref in parents}
    assert not any(ref.startswith(public+'artifacts/') for ref in facts['references'])
    unpublished=artifact_memory(public+'artifacts/a/residual.txt','W001-I001')
    unpublished_facts=accepted_prefix._research_memory_facts(root,prefix,job,
        dict(research_memory=unpublished),dict(materials=[]),None)
    assert research_memory.project(unpublished,**unpublished_facts,source={})['diagnostics']==[
        dict(pointer=f'/research_memory/clues/0/evidence/{index}/ref',reason='evidence_original_unavailable')
        for index in (0,1)]
    def no_reads(*args,**kwargs):raise AssertionError('Memory consumers use produced assignment facts')
    monkeypatch.setattr(c,'read',no_reads)
    monkeypatch.setattr(c,'regular',no_reads)
    monkeypatch.setattr(accepted_prefix,'member',no_reads)
    projected=research_memory.project(value,**facts,source=dict(original='legacy-memory.json'))
    assert projected['diagnostics']==[]
    assert {key:item for key,item in projected['clues'][0].items() if key!='source'}==value['clues'][0]
    preview=research_memory.preview({},memory=projected,source={})
    assert preview['clues']==projected['clues']
    # Old accepted memory remains historical context. It cannot confer a new
    # current assignment on the same spelling after the selected inputs change.
    prior=dict(candidate_memory=projected);before=copy.deepcopy(prior)
    changed=dict(job,direct_materials=[],material_refs=[])
    new_facts=accepted_prefix._research_memory_facts(root,prefix,changed,
        dict(research_memory=value),dict(materials=[]),None,prior=prior)
    assert not set(parents)&new_facts['references'].keys()
    retained=research_memory.retain(prior,changed,dict(research_memory=value),
        source=dict(original='new-memory.json'),facts=new_facts)
    assert retained['clues']==projected['clues'] and retained['source']==projected['source']
    assert retained['update_diagnostics']==[
        dict(pointer=f'/research_memory/clues/0/evidence/{index}/ref',reason='evidence_original_unavailable')
        for index in (0,1)]
    assert prior==before and all(path.read_bytes()==original for path,original in originals.items())


@pytest.mark.parametrize('changed',['foreign_origin','wrong_list_path','wrong_material_path','missing_original'])
def test_current_assignment_owner_rejects_changed_binding_or_missing_original(assigned_artifact_memory_job,changed):
    from scidiscovery.research_loop import handoff_state,material_references
    root,job,work,_,_,parents=assigned_artifact_memory_job
    sources={}
    loaded=c.read_job(root/'jobs/002.json',sources=sources)
    refs=copy.deepcopy(loaded['material_refs'])
    if changed=='foreign_origin':
        refs[0]['list_ref']['origin_identity']['goal_id']='foreign-origin'
        with pytest.raises(ValueError,match='differs from its exact producer'):
            material_references.materials(refs,sources=sources)
    elif changed=='wrong_list_path':
        refs[0]['list_ref']['path']=str(root/'native-evidence/001/wrong-original.json')
        with pytest.raises(ValueError,match='differs from its exact producer'):
            material_references.materials(refs,sources=sources)
    elif changed=='wrong_material_path':
        material=copy.deepcopy(loaded['direct_materials'][0]);material['path']=parents[0]+'.wrong'
        with pytest.raises(ValueError,match='differs from its exact producer list'):
            material_references.references([material],sources=sources)
    else:
        (work/'artifacts/a/residual.txt').unlink()
        assert (work/'artifacts/b/residual.txt').read_bytes()==b'counterevidence\n'
        with pytest.raises(FileNotFoundError):
            handoff_state.material_paths(root,loaded,sources=sources)


@pytest.mark.parametrize('unbound',[False,True])
def test_unresolved_execution_facts_survive_material_memory_and_do_not_freeze_handoff(
        assigned_artifact_memory_job,monkeypatch,unbound):
    """Synthetic accepted facts test handoff, without launching or replaying calls."""
    from scidiscovery.research_loop import execution_facts
    root,job,_,_,public,parents=assigned_artifact_memory_job
    facts=[execution_facts.accepted_fact(call_id='unresolved-original',status='unknown',
        accepted=dict(call_id='unresolved-original'),observed=None,outputs=None,observation_basis='accepted_call'),
        execution_facts.accepted_fact(call_id='failed-original',status='known_failed',
            accepted=dict(call_id='failed-original'),observed=dict(public_result=dict(result=dict(status='missing'))),
            outputs=[],observation_basis='accepted_terminal',native_state='failed',public_error=dict(
                code='process_failed',returncode=9,terminal_observed=True,cleanup_confirmed=True))]
    view=execution_facts.render(facts=facts,scope=dict(kind='stopped_worker',node='W002'),
        public_refs={'unresolved-original':dict(reconcile=['work/experiment/status.json'])},coverage='accepted_scope')
    accept=c.accept_current_inventory
    def with_execution_facts(root,step):
        inventory=accept(root,step)
        assert step==2
        inventory.execution_fact_view=view
        return inventory
    monkeypatch.setattr(c,'accept_current_inventory',with_execution_facts)
    update=artifact_memory(*parents,'artifacts/missing.txt') if unbound else artifact_memory(*parents)
    _,_,record=finish_memory(root,2,[1],update)
    originals={path:path.read_bytes() for path in (root/'jobs/002.json',record/'usage.json',record/'result-identity.json')}
    successor=c.build_job(root,3,'W',[2])
    task=c.science_view(successor,root)
    retained=task['execution_facts'];calls={row['call_id']:row for row in retained['calls']}
    assert retained['unresolved_calls']==1
    assert calls['unresolved-original']['status']=='unknown'
    assert calls['unresolved-original']['public_error']['code']=='terminal_evidence_missing'
    assert calls['failed-original']['status']=='known_failed' and calls['failed-original']['scientific_result']=='missing'
    assert calls['failed-original']['public_error']==dict(
        code='process_failed',returncode=9,terminal_observed=True,cleanup_confirmed=True)
    memory=public_candidate_memory(root,successor,task)
    assert_compact_memory_preview(task['lineage']['research_preview'],memory)
    assert memory['source']['source_step']==(1 if unbound else 2)
    if unbound:
        assert memory['update_source']['source_step']==2
        assert memory['update_diagnostics']==[
            dict(pointer='/research_memory/clues/0/evidence/2/ref',reason='evidence_original_unavailable')]
        assert task['lineage']['research_preview']['update_diagnostics']==memory['update_diagnostics']
    assert [row['ref'] for row in memory['clues'][0]['evidence']]==[
        public+path.removeprefix('inputs/parents/001/') for path in parents]
    assert [row['relation'] for row in memory['clues'][0]['evidence']]==['supports','opposes']
    assert successor['step']==3 and successor['role']=='W'
    assert all(path.read_bytes()==original for path,original in originals.items())


@pytest.mark.parametrize('unbound',[
    'residual.txt','artifacts/residual.txt','W001-C001',
    'inputs/parents/999/artifacts/a/residual.txt',
    'inputs/history/nodes/foreign/001/artifacts/a/residual.txt',
])
def test_unbound_or_ambiguous_artifact_rejects_whole_snapshot_with_counterevidence(tmp_path,unbound):
    from test_scientific_guidance import prepare
    root=prepare(tmp_path,None,research_strategy_version=3)
    old=artifact_memory('artifacts/a/residual.txt','artifacts/b/residual.txt')
    _,_,first=finish_memory(root,1,[],old,files={'a/residual.txt':'positive','b/residual.txt':'negative'})
    first_bytes=(first/'science-output.json').read_bytes()
    initial=c.build_job(root,2,'W',[1])
    old_memory=public_candidate_memory(root,initial,c.science_view(initial,root))
    update=artifact_memory('artifacts/new.txt')
    update['question']='A new question requiring both evidence sources'
    update['clues'].append(artifact_memory('artifacts/new.txt',unbound)['clues'][0])
    _,_,second=finish_memory(root,2,[1],update,files={'new.txt':'new public residual'})
    new_bytes=(second/'science-output.json').read_bytes()
    job=c.build_job(root,3,'W',[2])
    view=c.science_view(job,root)
    preview=view['lineage']['research_preview']
    retained=public_candidate_memory(root,job,view)
    assert_compact_memory_preview(preview,retained)
    assert retained['question']==old_memory['question'] and retained['clues']==old_memory['clues']
    assert retained['candidates']==old_memory['candidates']
    assert retained['source']==old_memory['source']
    assert retained['update_source']['source_step']==2
    assert retained['update_diagnostics']==[
        dict(pointer='/research_memory/clues/1/evidence/1/ref',reason='evidence_original_unavailable')]
    assert preview['memory_source']==old_memory['source']
    assert preview['update_source']['source_step']==2
    assert preview['update_diagnostics']==retained['update_diagnostics']
    assert (first/'science-output.json').read_bytes()==first_bytes
    assert (second/'science-output.json').read_bytes()==new_bytes
    assert c.read(second/'science-output.json')['research_memory']==update


def test_memo_original_survives_publication_and_fork(tmp_path):
    from scidiscovery.research_loop import controller, experiments, fork_service, protocol, experiment_client
    from test_history_handoff import finish
    from test_scientific_guidance import prepare

    root = prepare(tmp_path, None, research_strategy_version=3)
    job = c.build_job(root, 1, 'W', [])
    records = experiment_client._record_directory_from_facts(root, 1, job)
    scope = protocol.stage_scope(root, job)
    from scidiscovery.research_loop import accepted_budget
    record = c.host_record(c.workspace(root, 1))
    task_ref = c.record_ref(root / 'jobs/001.json')
    intent = dict(task_ref=task_ref)
    c.write(record / 'native-intent.json', intent)
    accepted_budget.accept_native(root, 1, record, intent)
    config = dict(record_dir=str(records), scope=scope, research_strategy_version=3,
                  native_attempt=dict(number=0, execution_key=task_ref))
    experiments.publish_memo(config, kind='negative', text='Failed the residual check',
        refs=['artifacts/residual.txt'], applicability='original mesh')
    _, _, record = finish(root, 1, 'W', [], files={'residual.txt':'failed'}, stage_intent='handoff',
                          preserve_native_intent=True)
    selected = c.build_job(root, 2, 'W', [1])
    prefix = selected['history']['prefix']
    memory = accepted_prefix.navigation(root, prefix)['research']['candidate_memory']
    source = memory['clues'][0]['source']
    path = source['original'].removeprefix('inputs/history/')
    assert source['pointer'] == '/research_memory/clues/0'
    assert path.endswith('/memo-memory.json')
    assert c.read(accepted_prefix.visibility(root, prefix) / path)['research_memory']['clues'][0]['limited_negative'] == 'Failed the residual check'
    assert c.read(record / 'science-output.json').get('research_memory') is None
    with controller._writer(root):
        pass
    child = tmp_path / 'child'
    allowance = dict(max_tokens=200, max_seconds=30, max_steps=2)
    planned = fork_service.preview(root, 2, child, budget=allowance)
    fork_service.create(root, 2, child, budget=allowance, expected_preview_id=planned['preview_id'],
        operation_id='memo-memory-cut')
    child_page = accepted_prefix.visibility(child, accepted_prefix.current(child)) / path
    assert child_page.read_bytes() == (accepted_prefix.visibility(root, prefix) / path).read_bytes()


def test_fork_keeps_exact_public_artifact_memory_and_original_source(tmp_path):
    from scidiscovery.research_loop import controller,fork_runtime,fork_service
    from test_scientific_guidance import prepare
    parent=prepare(tmp_path,None,research_strategy_version=3)
    memory=artifact_memory('artifacts/residual.txt')
    _,work,record=finish_memory(parent,1,[],memory,files={'residual.txt':'retained source observation\n'})
    selected=c.build_job(parent,2,'W',[1])
    original_task=(c.workspace(parent,2)/'science-task.json').read_bytes()
    original_science=(record/'science-output.json').read_bytes()
    original_artifact=(work/'artifacts/residual.txt').read_bytes()
    task=c.science_view(selected,parent)
    preview=task['lineage']['research_preview']
    retained=public_candidate_memory(parent,selected,task)
    assert_compact_memory_preview(preview,retained)
    reference=retained['clues'][0]['evidence'][0]['ref']
    with controller._writer(parent):pass
    child=tmp_path/'child';allowance=dict(max_tokens=200,max_seconds=30,max_steps=2)
    planned=fork_service.preview(parent,2,child,budget=allowance)
    assert planned['status']=='fork_preview_ready'
    fork_service.create(parent,2,child,budget=allowance,expected_preview_id=planned['preview_id'],
        operation_id='artifact-memory-cut')
    inherited=fork_runtime.build_selected_job(child,2)
    view=c.read(c.workspace(child,2)/'science-task.json')
    assert view['lineage']['research_preview']==preview
    assert public_candidate_memory(child,inherited,view)==retained
    alias=accepted_prefix.visibility(child,accepted_prefix.current(child))/reference.removeprefix('inputs/history/')
    assert alias.read_bytes()==original_artifact
    member=accepted_prefix.member(child,accepted_prefix.current(child),1)
    assert member['origin_identity']==accepted_prefix.member(parent,selected['history']['prefix'],1)['origin_identity']
    assert (c.workspace(parent,2)/'science-task.json').read_bytes()==original_task
    assert (record/'science-output.json').read_bytes()==original_science
    assert (work/'artifacts/residual.txt').read_bytes()==original_artifact


@pytest.mark.parametrize('layout',['legacy','current'])
def test_current_managed_output_memory_accepts_exact_worker_path_only_from_its_sealed_source(tmp_path,monkeypatch,layout):
    """Already accepted old/new seals bind readable outputs without new I/O."""
    job=dict(step=1,role='W')
    prefix=dict(branch=dict(goal_id='goal',settings_ref=dict(path=str(tmp_path/'settings.json'))))
    work=c.workspace(tmp_path,1)
    name='diagnostics/metrics.json'
    def material(step,call,source):
        tail=(f'artifacts/experiments/{call}/artifacts/{name}' if layout=='legacy'
            else f'experiments/{call}/outputs/{name}')
        return dict(path=f'inputs/parents/{step:03d}/'+tail,source=str(source),size_bytes=17)
    alias=f'work/retained-experiments/retained-call/outputs/{name}'
    accepted=material(1,'retained-call',work/alias)
    lookalike=f'work/retained-experiments/authored-lookalike/outputs/{name}'
    foreign=f'work/retained-experiments/foreign-call/outputs/{name}'
    seal=dict(materials=[accepted,
        material(1,'authored-lookalike',work/f'artifacts/experiments/authored-lookalike/artifacts/{name}'),
        material(2,'foreign-call',c.workspace(tmp_path,2)/foreign)])
    before=copy.deepcopy(seal)
    missing='work/retained-experiments/retained-call/outputs/diagnostics/missing.json'
    unretained=f'work/retained-experiments/unretained-call/outputs/{name}'
    def no_reads(*args,**kwargs):raise AssertionError('Accepted seal facts must not reopen evidence')
    monkeypatch.setattr(c,'read',no_reads)
    monkeypatch.setattr(c,'regular',no_reads)
    facts=accepted_prefix._research_memory_facts(tmp_path,prefix,job,
        dict(research_memory=artifact_memory(alias)),seal,None)
    public=f'inputs/history/nodes/goal/001/artifacts/experiments/retained-call/artifacts/{name}'
    assert facts['references'][alias]==public
    # Preserve every previously supported alias of the same accepted output.
    index=sorted(row['path'] for row in seal['materials']).index(accepted['path'])+1
    for previous in (accepted['path'],f'experiments/retained-call/artifacts/{name}',
            f'artifacts/experiments/retained-call/artifacts/{name}',public,f'W001-I{index:03d}'):
        assert facts['references'][previous]==public
    projected=research_memory.project(artifact_memory(alias),**facts,source={'original':'science.json'})
    assert projected['diagnostics']==[]
    assert projected['clues'][0]['evidence'][0]['ref']==public
    for unavailable in (lookalike,foreign,missing,unretained):
        assert unavailable not in facts['references']
        rejected=research_memory.project(artifact_memory(alias,unavailable),**facts,source={})
        assert rejected['clues']==[]
        assert rejected['diagnostics']==[
            dict(pointer='/research_memory/clues/0/evidence/1/ref',reason='evidence_original_unavailable')]
    assert seal==before


@pytest.mark.parametrize('reference',[
    'inputs/parents/001/experiments/bad',
    'inputs/parents/001/experiments/call-1/result.json',
    'inputs/parents/001/experiments/call-1/wrong/result.json',
    'inputs/parents/001/experiments/call-1/outputs/a/../result.json',
    'inputs/parents/001/experiments/call-1/outputs//result.json',
    'inputs/parents/0001/experiments/call-1/outputs/result.json',
])
def test_malformed_assigned_managed_reference_is_rejected_while_retained_evidence_survives(
        tmp_path,monkeypatch,reference):
    """Use already accepted facts; no execution, replay or science reread."""
    prefix=dict(branch=dict(goal_id='goal',settings_ref=dict(path=str(tmp_path/'settings.json'))),cutoff=1)
    parent='inputs/parents/001/experiments/call-1/outputs/result.json'
    alias='work/retained-experiments/retained-call/outputs/result.json'
    job=dict(step=2,role='W',direct_materials=[dict(path=reference,size_bytes=17),dict(path=parent,size_bytes=17)])
    material=dict(path='inputs/parents/002/experiments/retained-call/outputs/result.json',
        source=str(c.workspace(tmp_path,2)/alias),size_bytes=17)
    seal=dict(materials=[material]);before=copy.deepcopy((job,seal))
    reads=[]
    monkeypatch.setattr(accepted_prefix,'member',lambda *args,**kwargs:dict(navigation=dict(path='nodes/goal/001/index.json')))
    monkeypatch.setattr(accepted_prefix,'visibility',lambda *args:tmp_path)
    monkeypatch.setattr(c,'regular',lambda path:path)
    def metadata_only(path):
        assert path==tmp_path/'nodes/goal/001/index.json'
        reads.append(path)
        return dict(implementations=[dict(id='W001-I001',path='artifacts/experiments/call-1/artifacts/result.json',size_bytes=17)])
    monkeypatch.setattr(c,'read',metadata_only)
    value=artifact_memory(reference,parent,alias)
    facts=accepted_prefix._research_memory_facts(tmp_path,prefix,job,dict(research_memory=value),seal,None)
    assert reference not in facts['references']
    assert reads==[tmp_path/'nodes/goal/001/index.json']
    projected=research_memory.project(artifact_memory(parent,alias),**facts,source={})
    assert projected['diagnostics']==[]
    assert [row['ref'] for row in projected['clues'][0]['evidence']]==[
        'inputs/history/nodes/goal/001/artifacts/experiments/call-1/artifacts/result.json',
        'inputs/history/nodes/goal/002/artifacts/experiments/retained-call/artifacts/result.json']
    rejected=research_memory.project(artifact_memory(reference),**facts,source={})
    assert rejected['clues']==[] and rejected['diagnostics']==[
        dict(pointer='/research_memory/clues/0/evidence/0/ref',reason='evidence_original_unavailable')]
    assert (job,seal)==before


def test_managed_navigation_requires_matching_step_and_preserves_history_and_author_paths():
    managed='inputs/parents/001/experiments/call-1/outputs/nested/result.json'
    assert accepted_prefix._material_nav_path(1,managed)=='artifacts/experiments/call-1/artifacts/nested/result.json'
    assert accepted_prefix._material_nav_path(2,managed) is None
    for tail in ('artifacts/experiments/call-1/artifacts/nested/result.json','artifacts/authored/result.json'):
        assert accepted_prefix._material_nav_path(1,'inputs/parents/001/'+tail)==tail


@pytest.fixture
def memory_managed_local(tmp_path,monkeypatch):
    """Reuse the trusted host fixture only here, without module-wide autouse."""
    from execution_fixtures import execution_registry
    from test_local_managed import local
    registration=execution_registry.__wrapped__(tmp_path,monkeypatch)
    yield from local.__wrapped__(tmp_path,registration)


@pytest.mark.process_e2e
def test_declared_managed_candidate_and_artifact_memory_reach_successor(
        tmp_path,monkeypatch,capsys,memory_managed_local):
    """Real local Python/result/seal path; the host seam proves no isolation."""
    from scidiscovery.research_loop import execution,experiments as e,local_experiments,worker_execution_bridge as bridge
    from test_nonlocal_execution_observation import case,research_path
    root,_,config,_=case(tmp_path,monkeypatch,executor='local_execution:command')
    directory=c.workspace(root,2)/'experiments/memory-candidate';directory.mkdir(parents=True)
    script=c.workspace(root,2)/'code/run.py'
    declaration=dict(version=1,metrics=[dict(name='quality',value=1,evaluation_key='synthetic/public',direction='max')],
        outputs=[dict(path='artifacts/model.bin',label='Synthetic model')],
        candidates=[dict(label='Explicit synthetic candidate',metric='quality',artifact='artifacts/model.bin')])
    script.write_text('import pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"synthetic candidate; no scientific qualification")\n'
        'pathlib.Path("artifacts/result.json").write_text('+repr(json.dumps(declaration))+')\n')
    config_path=c.workspace(root,2)/'work/experiment-config.json'
    trusted=bridge._LOCAL_LAUNCH.get();output_alias=directory/'artifacts'
    def stage_outputs(body,accepted,command,cwd):
        # Preserve the existing fixture's original call/config/scope checks;
        # only provide the code-version output mapping normally made by the
        # native namespace. This symlink is no isolation evidence.
        command,cwd,finish=trusted(body,accepted,command,cwd)
        assert finish is None and 'code_version' in accepted and Path(cwd)==directory
        holder=local_experiments.artifact_directory(dict(body,execution_interface=accepted['interface']),accepted['call_id'])
        assert holder.is_dir()
        output_alias.symlink_to(holder,target_is_directory=True)
        return command,cwd,lambda *_:output_alias.unlink()
    token=bridge._LOCAL_LAUNCH.set(stage_outputs)
    try:
        exitcode=e.main(['--config',str(config_path),'run','--experiment-dir',str(directory),'--script',str(script),
            '--research',research_path(root,'1')])
    finally:
        bridge._LOCAL_LAUNCH.reset(token)
        if output_alias.is_symlink():output_alias.unlink()
    reply=json.loads(capsys.readouterr().out)
    stderr={}
    for fact in reply.get('execution_facts',{}).get('calls',[]):
        for locator in fact.get('navigation',{}).get('result',[]):
            if locator.endswith('/execution-logs/stderr.txt'):
                original=c.workspace(root,2)/locator
                stderr[locator]=(original.read_text(errors='replace') if original.is_file()
                    else 'Declared public stderr original unavailable')
    assert exitcode==0,dict(exitcode=exitcode,reply=reply,stderr=stderr)
    call=reply['call_id']
    assert reply['status']=='known_success' and reply['result']['candidates']==declaration['candidates']
    original_result=local_experiments.artifact_directory(config,call)/'result.json'
    result_bytes=original_result.read_bytes()
    public_outputs=reply['execution_facts']['calls'][0]['navigation']['result']
    retained_model=next(path for path in public_outputs if Path(path).name=='model.bin')
    memory=selected_memory();row=memory['candidates'][0]
    row.update(candidate=dict(call_id=call,artifact='artifacts/model.bin'),data='Synthetic public fixture',
        evaluation='Declared synthetic quality; no independent validation',evidence=[
            dict(ref=retained_model,relation='supports',note='The exact declared candidate exists'),
            dict(ref=f'artifacts/experiments/{call}/artifacts/result.json',relation='opposes',
                note='The synthetic measurement does not establish scientific validity')])
    _,_,record=finish_memory(root,2,[1],memory,preserve_native_intent=True)
    raw_bytes=(record/'science-output.json').read_bytes()
    prefix=accepted_prefix.current(root)
    base='inputs/history/'+str(Path(prefix['tip']['navigation']['path']).parent)+'/'
    expected=[base+f'artifacts/experiments/{call}/artifacts/{name}' for name in ('model.bin','result.json')]
    job=c.build_job(root,3,'W',[2]);view=c.science_view(job,root)
    public=accepted_prefix.visibility(root,job['history']['prefix'])
    research_index=view['lineage']['indexes']['research']
    retained=public_candidate_memory(root,job,view)['candidates'][0]
    assert retained['candidate']=='W002-C001/artifacts/model.bin'
    assert [item['ref'] for item in retained['evidence']]==expected
    assert [item['relation'] for item in retained['evidence']]==['supports','opposes']
    assert retained['source']['source_step']==2
    assert retained['failure_condition']==row['failure_condition'] and retained['limitations']==row['limitations']
    observed=c.read(root/c.read(execution.record(root,2)/'result-identity.json')['observations']['path'])
    assert observed['managed_calls'][0]['execution']['result']['candidates']==declaration['candidates']
    assert (public/expected[0].removeprefix('inputs/history/')).read_bytes()==b'synthetic candidate; no scientific qualification'
    assert (public/expected[1].removeprefix('inputs/history/')).read_bytes()==result_bytes
    assert original_result.read_bytes()==result_bytes and (record/'science-output.json').read_bytes()==raw_bytes
    assert c.read(record/'science-output.json')['research_memory']==memory


def test_compact_memory_round_trip_keeps_mixed_sources_and_exact_evidence():
    value=selected_memory()
    value['clues']=[dict(observed_fact='A limited negative',applicability='Only this public split',
        limited_negative='No broader failure is established',evidence=value['candidates'][0]['evidence'])]
    memory=research_memory.project(value,**memory_facts(),source=dict(source_step=1,source_role='W',original='original.json'))
    memory['clues'][0]['source']=dict(source_step=9,source_role='W',original='other.json',pointer='/research_memory/clues/2')
    before=copy.deepcopy(memory)
    encoded=research_memory.compact(memory)
    assert 'source' not in encoded['candidates'][0]
    assert encoded['candidates'][0]['pointer']=='/research_memory/candidates/0'
    assert encoded['clues'][0]['source']==memory['clues'][0]['source']
    assert encoded['evidence_base']=='inputs/history/'
    assert encoded['clues'][0]['evidence'][0]['ref']=='observation.json'
    assert research_memory.expand(encoded)==before and memory==before
    assert research_memory.compact(research_memory.expand(encoded))==encoded


@pytest.mark.parametrize('relative',['inputs/history/calibration.csv','train.csv'])
def test_compact_memory_restores_input_named_artifacts_from_the_shared_base(relative):
    base='inputs/history/nodes/goal/001/artifacts/'
    references=[base+relative,base+'control.csv']
    value=selected_memory()
    value['candidates'][0]['evidence']=[dict(ref=ref,relation='supports',note='Exact retained artifact')
        for ref in references]
    facts=dict(memory_facts(),references={ref:ref for ref in references})
    memory=research_memory.project(value,**facts,source=dict(source_step=1,source_role='W',original='original.json'))
    before=copy.deepcopy(memory)
    encoded=research_memory.compact(memory)
    frozen=copy.deepcopy(encoded)
    assert encoded['evidence_base']==base
    assert encoded['candidates'][0]['evidence'][0]['ref']==relative
    assert research_memory.expand(encoded)==memory==before
    assert encoded==frozen
    assert research_memory.compact(research_memory.expand(encoded))==encoded


@pytest.mark.parametrize('base,ref',[
    ('inputs/history/','observation.json'),
    ('inputs/history/nodes/goal/001/artifacts/','inputs/train.csv'),
    ('inputs/history/nodes/goal/001/artifacts/','inputs/history/calibration.csv'),
    (None,'inputs/history/nodes/goal/001/artifacts/inputs/train.csv'),
    (None,'inputs/train.csv'),
])
def test_frozen_compact_memory_uses_only_its_explicit_evidence_base(base,ref):
    encoded=dict(format='compact-v1',source={},question='A retained question',
        clues=[dict(observed_fact='A retained observation',
            evidence=[dict(ref=ref,relation='unknown',note='Exact original')])])
    if base is not None:encoded['evidence_base']=base
    before=copy.deepcopy(encoded)
    result=research_memory.expand(encoded)
    assert result==dict(source={},question='A retained question',candidates=[],diagnostics=[],
        clues=[dict(observed_fact='A retained observation',
            evidence=[dict(ref=(base or '')+ref,relation='unknown',note='Exact original')])])
    assert encoded==before


@pytest.mark.parametrize('ref',['/absolute.csv','../train.csv','inputs/../train.csv','inputs//train.csv'])
def test_compact_memory_rejects_invalid_relative_evidence_with_a_base(ref):
    encoded=dict(format='compact-v1',evidence_base='inputs/history/nodes/goal/001/artifacts/',
        candidates=[dict(evidence=[dict(ref=ref)])])
    before=copy.deepcopy(encoded)
    with pytest.raises(ValueError,match='Exact relative memory evidence'):
        research_memory.expand(encoded)
    assert encoded==before


@pytest.mark.parametrize('collections',[{},dict(clues=[],diagnostics=[])])
def test_compact_memory_without_question_preserves_explicit_empty_collections(collections):
    memory=dict(source={'original':'legacy.json'},candidates=[],**collections)
    before=copy.deepcopy(memory)
    encoded=research_memory.compact(memory)
    assert research_memory.expand(encoded)==memory==before
    assert {key:encoded[key] for key in collections}==collections
    # Frozen omitted fields carry no evidence that they ever existed.
    assert research_memory.expand(dict(format='compact-v1',source=memory['source']))==dict(
        source=memory['source'],candidates=[])


def test_compact_navigation_keeps_complete_differently_scoped_claims_and_author_bindings():
    memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'old.json'})
    navigation={}
    for step,role,purpose in ((1,'W',None),(2,'A','worker_consultation'),(3,'A',None)):
        navigation=lineage.research_navigation(navigation,dict(step=step,role=role,purpose=purpose,research_strategy_version=3),
            dict(summary=f'Distinct {purpose or role} claim',limitations=[f'Scope of step {step}']),
            node_path=f'nodes/goal/{step:03d}',retained_memory=memory)
    before=copy.deepcopy(navigation)
    compact=research_memory.compact_navigation(navigation)
    assert compact['navigation_base']=='inputs/history/nodes/goal/'
    assert compact['current_author_ref']==dict(pointer='/latest_assessment')
    assert compact['previous_ref']==dict(pointer='/latest_consultation_a')
    assert compact['latest_assessment']['summary']!=compact['latest_consultation_a']['summary']
    assert research_memory.expand_navigation(compact)==navigation==before
    assert research_memory.resolve(compact,load=lambda ref:pytest.fail('Inline memory'))['current_author']==navigation['current_author']


def test_memory_reference_is_direct_and_changed_rejection_publishes_a_snapshot():
    memory=research_memory.project(selected_memory(),**memory_facts(),source=dict(source_step=1,source_role='W'))
    science=dict(summary='Retain the conditional finding',limitations=[])
    first=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),science,
        node_path='nodes/goal/001',retained_memory=memory)
    reference=dict(path='inputs/history/nodes/goal/001/research.json',pointer='/candidate_memory')
    accepted=research_memory.resolve(first,load=lambda ref:pytest.fail('Inline memory must not reopen a page'),current_ref=reference)
    second=lineage.research_navigation(accepted,dict(role='H',step=2,research_strategy_version=3),science,node_path='nodes/goal/002')
    assert 'candidate_memory' not in second and second['candidate_memory_ref']==reference
    loaded=[]
    resolved=research_memory.resolve(second,load=lambda ref:(loaded.append(ref) or first))
    third=lineage.research_navigation(resolved,dict(role='A',step=3,research_strategy_version=3),science,node_path='nodes/goal/003')
    assert third['candidate_memory_ref']==reference and loaded==[reference]
    with pytest.raises(ValueError,match='directly'):
        research_memory.resolve(third,load=lambda ref:second)
    rejected=lineage.research_navigation(resolved,dict(role='W',step=3,research_strategy_version=3),
        dict(science,research_memory='invalid'),node_path='nodes/goal/003',memory_facts=memory_facts())
    assert 'candidate_memory_ref' not in rejected
    updated=research_memory.expand(rejected['candidate_memory'])
    assert updated['candidates']==memory['candidates'] and updated['source']==memory['source']
    assert updated['update_source']['source_step']==3 and updated['update_diagnostics']


def test_compact_empty_failed_and_unsubmitted_memory_remain_distinct():
    empty=research_memory.project(dict(question='',candidates=[],clues=[]),**memory_facts(),source={'original':'clear.json'})
    failed=research_memory.project('invalid',**memory_facts(),source={'original':'failed.json'})
    assert research_memory.expand(research_memory.compact(empty))==empty
    assert research_memory.expand(research_memory.compact(failed))==failed
    omitted=lineage.research_navigation({},dict(role='H',step=1,research_strategy_version=3),
        dict(summary='No selected memory',limitations=[]),node_path='nodes/goal/001')
    assert 'candidate_memory' not in omitted and 'candidate_memory_ref' not in omitted


def test_direct_memory_reference_can_read_a_frozen_legacy_inline_index():
    memory=research_memory.project(selected_memory(),**memory_facts(),source={'original':'old.json'})
    old=dict(research=dict(candidate_memory=memory))
    before=copy.deepcopy(old)
    reference=dict(path='inputs/history/nodes/001/index.json',pointer='/research/candidate_memory')
    research=research_memory.resolve(dict(candidate_memory_ref=reference),load=lambda ref:old)
    assert research['candidate_memory']==memory and old==before
    assert research['candidate_memory_ref']==reference


def test_accepted_memory_references_reach_ui_and_fork_without_chains(tmp_path):
    from scidiscovery.research_loop import controller,fork_runtime,fork_service,instance_display
    from test_history_handoff import finish
    from test_scientific_guidance import prepare
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish_memory(root,1,[],artifact_memory('artifacts/inputs/train.csv','artifacts/control.txt'),
        files={'inputs/train.csv':'conditional evidence','control.txt':'retained control'})
    finish(root,2,'H',[1],action='analyze')
    finish(root,3,'A',[1,2],action='continue_w')
    selected=c.build_job(root,4,'W',[3])
    prefix=selected['history']['prefix'];public=accepted_prefix.visibility(root,prefix)
    first=accepted_prefix.member(root,prefix,1)
    content_path=Path(first['navigation']['path']).with_name('research.json')
    expected=dict(path='inputs/history/'+content_path.as_posix(),pointer='/candidate_memory')
    assert selected['history']['view']['indexes']['research']==expected['path']
    for step in (2,3):
        owner=accepted_prefix.member(root,prefix,step)
        page=c.read(public/Path(owner['navigation']['path']).with_name('research.json'))
        assert page['candidate_memory_ref']==expected and 'candidate_memory' not in page
        assert owner['research_ref']['size_bytes']==len(research_memory.publication_bytes(page))
    retained=accepted_prefix.navigation(root,prefix)['research']['candidate_memory']
    assert [item['ref'] for item in retained['clues'][0]['evidence']]==[
        'inputs/history/'+content_path.parent.as_posix()+'/artifacts/'+path
        for path in ('inputs/train.csv','control.txt')]
    displayed=instance_display.node(root,3)
    assert displayed['research']['candidate_memory']==retained
    assert public/content_path in displayed['navigation_paths']
    assert displayed['navigation_fingerprint'] is not None
    with controller._writer(root):pass
    child=tmp_path/'child';allowance=dict(max_tokens=200,max_seconds=30,max_steps=1)
    planned=fork_service.preview(root,4,child,budget=allowance)
    fork_service.create(root,4,child,budget=allowance,expected_preview_id=planned['preview_id'],operation_id='memory-direct-reference')
    fork_runtime.build_selected_job(child,4)
    inherited=accepted_prefix.navigation(child,accepted_prefix.current(child))['research']['candidate_memory']
    assert inherited==retained


def test_memo_delta_overflow_does_not_silently_drop_repeated_prior_negative_or_correction():
    evidence=[dict(ref='inputs/history/observation.json',relation='opposes',note='Retained observation')]
    old_source=dict(source_step=1,source_role='W',
        original='inputs/history/nodes/goal/001/scientific-original.json')
    new_source=dict(source_step=2,source_role='W',
        original='inputs/history/nodes/goal/002/memo-memory.json')
    prior_x=dict(limited_negative='Prior negative X',applicability='Scope X',evidence=evidence)
    prior_y=dict(limited_negative='Prior negative Y',applicability='Scope Y',evidence=evidence)
    previous=research_memory.project(dict(question='Prior question',clues=[prior_x,prior_y]),
        **memory_facts(),source=old_source)
    target_y=dict(original=old_source['original'],pointer='/research_memory/clues/1')
    # Current step overflows MAX_MERGED_CLUES: correction C and repeated X fall in the dropped prefix.
    delta=dict(question='',clues=[
        dict(observed_fact='Corrected Y',supersedes=target_y,evidence=evidence),
        dict(limited_negative='Prior negative X',applicability='Scope X',evidence=evidence),
        *[dict(limited_negative=f'New negative {index}',applicability='Scope N',evidence=evidence)
            for index in range(research_memory.MAX_MERGED_CLUES)]])
    result=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=delta),source=new_source,facts=memory_facts(),memo_delta=True)
    assert len(result['clues'])==research_memory.MAX_MERGED_CLUES
    assert result['omitted_clues']==2
    assert all(row.get('limited_negative')!='Prior negative X' for row in result['clues'])
    assert result['retained_negatives'][0]==previous['clues'][0]
    assert result['retained_negatives'][1]==dict(previous['clues'][1],
        superseded_by=dict(new_source,pointer='/research_memory/clues/0'))
    assert 'omitted_retained_negatives' not in result
    assert research_memory.expand(research_memory.compact(result))==result

    # When retained negatives are also at capacity, the dropped repeated prior negative
    # is accounted in omitted_retained_negatives rather than silently vanishing.
    many_prior=research_memory.project(dict(question='Prior question',clues=[
        prior_x,
        *[dict(limited_negative=f'Prior negative {index}',applicability='Scope P',evidence=evidence)
            for index in range(research_memory.MAX_RETAINED_NEGATIVES)]]),
        **memory_facts(),source=old_source)
    overflow_delta=dict(question='',clues=[
        dict(limited_negative='Prior negative X',applicability='Scope X',evidence=evidence),
        *[dict(limited_negative=f'New negative {index}',applicability='Scope N',evidence=evidence)
            for index in range(research_memory.MAX_MERGED_CLUES)]])
    overflow=research_memory.retain(dict(candidate_memory=many_prior),dict(role='W',research_strategy_version=3),
        dict(research_memory=overflow_delta),source=new_source,facts=memory_facts(),memo_delta=True)
    assert len(overflow['clues'])==research_memory.MAX_MERGED_CLUES
    assert overflow['omitted_clues']==1
    assert overflow['retained_negatives']==many_prior['clues'][1:]
    assert overflow['omitted_retained_negatives']==1
    assert research_memory.expand(research_memory.compact(overflow))==overflow
