"""A realistic W final output reaches its successor whole; larger ones trim by whole rows."""
from copy import deepcopy
import json

import pytest

from scidiscovery.research_loop import checkpoint, history, lineage, research_memory, research_notes
from test_execution_facts import fact, view
from test_research_memory import constant_prefix_memory_job  # noqa: F401  (pytest fixture)


def _size(value):
    return len((json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode())


def _candidate(index):
    return dict(candidate=f'W001-C{index:03d}/artifacts/model',
        data=f'Public split {index} with the retained preprocessing; '+'rows filtered by the declared quality mask. '*4,
        evaluation='Held-out loss and calibration error on the retained public rows; '+'computed per fold and averaged. '*4,
        evidence=[dict(ref=f'inputs/history/observation-{index}.json',relation='supports',
            note='Improvement holds for this initialization and split only. '*3)],
        failure_condition='The gain disappears when the learning rate is doubled or the mask is removed. '*2,
        open_question='Does the gain survive an independent sample drawn after the cutoff? '*2,
        limitations=['No independent final sample.','Only one optimizer was compared.',
            'Variance across seeds was measured on three seeds only.'])


def _clue(index):
    return dict(limited_negative=f'Mechanism {index} showed no gain under zero initialization. '*2,
        applicability='Only this optimizer and the retained public split. '*2,
        evidence=[dict(ref=f'inputs/history/observation-{index}.json',relation='opposes',
            note='Conditional negative; other initializations are untested. '*2)])


def _science(candidates=3, clues=4):
    memory=dict(question='Which mechanism explains the plateau after the first improvement?',
        candidates=[_candidate(index) for index in range(1,candidates+1)],
        clues=[_clue(index) for index in range(1,clues+1)],
        next_step=dict(action='Compare candidate 2 against candidate 3 on a fresh seed set.',
            reason='Their difference is within seed variance on the current evidence.'))
    return dict(summary='Three candidates improve the public metric; their ranking is not yet resolved. '*6,
        scientific_result='The plateau is explained by optimizer sensitivity in two of three mechanisms. '*18,
        limitations=[f'Limitation {index}: only the retained public split was evaluated under one protocol. '
            for index in range(6)],
        stage_intent='handoff',research_memory=memory)


def _bound_memory(science):
    memory=science['research_memory']
    candidates={json.dumps(row['candidate'],ensure_ascii=False,sort_keys=True):row['candidate']
        for row in memory['candidates']}
    references={item['ref']:item['ref'] for row in memory['candidates']+memory['clues'] for item in row['evidence']}
    projected=research_memory.project(memory,candidates=candidates,references=references,
        source=dict(source_step=1,source_role='W',original='inputs/history/nodes/001/scientific-original.json'))
    assert projected['diagnostics']==[]
    return projected


def _sealed_preview(science):
    return research_memory.fit_preview(research_memory.preview(science,memory=_bound_memory(science),
        source=dict(source_step=1,source_role='W',original='inputs/history/nodes/001/scientific-original.json')),
        max_bytes=history.MAX_HANDOFF_PREVIEW_BYTES)


def _assert_complete(value, science):
    memory=science['research_memory']
    assert value['scientific_summary']==science['summary']
    assert value['current_understanding']==science['scientific_result']
    assert value['limitations']==science['limitations']
    assert value['question']==memory['question'] and value['next_step']==memory['next_step']
    assert len(value['candidates'])==3 and len(value['clues'])==4
    assert [row['data'] for row in value['candidates']]==[row['data'] for row in memory['candidates']]
    assert [row['limited_negative'] for row in value['clues']]==[row['limited_negative'] for row in memory['clues']]
    assert all(value[key]==0 for key in ('omitted_summary','omitted_understanding','omitted_limitations',
        'omitted_question','omitted_next_step','omitted_candidates','omitted_clues'))
    assert 'diagnostics' not in value and 'omitted_diagnostics' not in value


def _notes(count=8):
    records=[dict(version=1,note_id=f'batch-{index}',call_id=f'{index:04d}-call',scope=dict(step=1),
        author_attempt=dict(number=0,execution_key={}),supersedes=None,
        preview=dict(version=1,status='available',text=f'Batch {index}: gain only at this seed range.',truncated=False))
        for index in range(1,count+1)]
    return research_notes.render(records,scope=dict(kind='stopped_worker',node='W001',attempt=0),public_refs={})


def _stopped_brief(science, notes):
    value=dict(binding=dict(attempt=0),science=dict(status='present'),materials=[],omitted_materials=0,
        material_status='observed',missing_native_originals=[])
    return checkpoint._make_brief(dict(step=1,role='W',history={}),value,science=science,
        execution_view=view([fact('0001-call'),fact('0002-call','unknown')],node='W001'),research_note_view=notes)


def test_realistic_output_size_is_within_the_new_bounds():
    science=_science()
    assert 8000<_size(science)<12000
    assert history.MAX_HANDOFF_PREVIEW_BYTES==16384 and checkpoint.MAX_BRIEF_BYTES==16384


def test_sealed_handoff_preview_keeps_every_authored_row(constant_prefix_memory_job):
    _,job,_=constant_prefix_memory_job
    science=_science()
    preview=_sealed_preview(science)
    _assert_complete(preview,science)
    # The lineage envelope shares the bound but keeps its navigation within the old brief size.
    navigation={key:value for key,value in job['history']['view'].items() if key!='research_preview'}
    shared=lineage.bounded_brief(deepcopy(navigation),research_preview=preview)
    _assert_complete(shared['research_preview'],science)
    assert _size(shared)<=history.MAX_HANDOFF_PREVIEW_BYTES
    assert _size({key:value for key,value in shared.items() if key!='research_preview'})<=history.MAX_BRIEF_BYTES
    # Bounding the complete view again in place keeps the preview rows.
    again=deepcopy(shared)
    lineage.bounded_brief(again)
    assert again['research_preview']==shared['research_preview']


def test_stopped_fragment_brief_carries_unsealed_memory_and_note_rows():
    science=_science();notes=_notes()
    assert notes['notes']
    brief=_stopped_brief(science,notes)
    assert brief['scientific_summary']==science['summary']
    if 'current_understanding' in brief:
        assert brief['current_understanding']==science['scientific_result']
    assert brief['omitted_understanding']==int('current_understanding' not in brief)
    assert brief['limitations']==science['limitations']
    assert brief['question']==science['research_memory']['question']
    assert brief['next_step']==science['research_memory']['next_step']
    assert len(brief.get('candidates',[]))+brief['omitted_candidates']==len(science['research_memory']['candidates'])
    assert all(row in science['research_memory']['candidates'] for row in brief.get('candidates',[]))
    assert brief['clues']==science['research_memory']['clues']
    assert all(brief[key]==0 for key in ('omitted_summary','omitted_limitations',
        'omitted_question','omitted_next_step','omitted_clues'))
    assert brief['research_notes']['notes']
    assert all(row in notes['notes'] for row in brief['research_notes']['notes'])
    assert len(brief['research_notes']['notes'])+brief['research_notes']['omitted_rows']==len(notes['notes'])+notes['omitted_rows']
    # The unresolved call keeps first priority; every call is shown or counted.
    calls=brief['execution_facts']['calls']
    assert [row['call_id'] for row in calls if row['status']=='unknown']==['0002-call']
    assert len(calls)+brief['execution_facts']['omitted_rows']==2
    assert _size(brief)<=checkpoint.NEW_BRIEF_BYTES
    # When an overflow details page is enabled, every displaced authored row is preserved whole.
    details={}
    value=dict(binding=dict(attempt=0),science=dict(status='present'),materials=[],omitted_materials=0,
        material_status='observed',missing_native_originals=[])
    compact=checkpoint._make_brief(dict(step=1,role='W',history={}),value,science=science,
        execution_view=view([fact('0001-call'),fact('0002-call','unknown')],node='W001'),
        research_note_view=notes,details=details)
    assert _size(compact)<=checkpoint.COMPACT_BRIEF_BYTES
    assert details['source']==compact['source']==brief['source']
    assert checkpoint.resume_parts(dict(version=2,brief=compact,details=details))==(compact,details)
    displaced_candidates=[row['value'] for row in details['claims'] if row['kind']=='candidate']
    displaced_clues=[row['value'] for row in details['claims'] if row['kind']=='clue']
    assert compact.get('candidates',[])+displaced_candidates==science['research_memory']['candidates']
    assert compact.get('clues',[])+displaced_clues==science['research_memory']['clues']
    assert compact['omitted_candidates']==len(displaced_candidates)
    assert compact['omitted_clues']==len(displaced_clues)
    for field,kind,authored,omitted in (
            ('scientific_summary','summary',science['summary'],'omitted_summary'),
            ('current_understanding','understanding',science['scientific_result'],'omitted_understanding'),
            ('question','question',science['research_memory']['question'],'omitted_question'),
            ('next_step','next_step',science['research_memory']['next_step'],'omitted_next_step')):
        retained=[compact[field]] if field in compact else []
        displaced=[row['value'] for row in details['claims'] if row['kind']==kind]
        assert retained+displaced==[authored]
        assert compact[omitted]==len(displaced)
    # Limitations accompany every retained or displaced summary and understanding.
    retained_claim=any(field in compact for field in ('scientific_summary','current_understanding'))
    assert compact.get('limitations',[])==(science['limitations'] if retained_claim else [])
    assert compact['omitted_limitations']==(0 if retained_claim else len(science['limitations']))
    if any(row['kind'] in {'summary','understanding'} for row in details['claims']):
        assert details['limitations']==science['limitations']


def test_oversized_output_is_trimmed_by_whole_rows_with_counts():
    science=_science(candidates=20,clues=20)
    assert _size(science)>2*16384
    memory=science['research_memory']
    preview=_sealed_preview(science)
    brief=_stopped_brief(science,_notes())
    for value,cap in ((preview,history.MAX_HANDOFF_PREVIEW_BYTES),(brief,checkpoint.MAX_BRIEF_BYTES)):
        assert _size(value)<=cap
        assert value['omitted_candidates']+value['omitted_clues']>0
        assert len(value.get('candidates',[]))+value['omitted_candidates']==len(memory['candidates'])
        assert len(value.get('clues',[]))+value['omitted_clues']==len(memory['clues'])
        # Retained rows are complete, never shortened.
        source={row['candidate'] if isinstance(row['candidate'],str) else None:row for row in memory['candidates']}
        for row in value.get('candidates',[]):
            assert row['data']==source[row['candidate']]['data']
            assert row['limitations']==source[row['candidate']]['limitations']
        for row in value.get('clues',[]):
            assert row['limited_negative'] in [item['limited_negative'] for item in memory['clues']]
    assert brief['truncated']


@pytest.mark.parametrize('diagnostic_count',[1,300])
def test_rejected_memory_reaches_lineage_preview_with_bounded_diagnostics_and_both_originals(
        constant_prefix_memory_job,tmp_path,monkeypatch,diagnostic_count):
    _,job,_=constant_prefix_memory_job
    old_science=_science();prior=dict(candidate_memory=_bound_memory(old_science))
    new_science=_science(candidates=1,clues=1)
    new_science['summary']='新观察仍在本次原文中。'*20
    new_science['research_memory']['question']='A new question that the rejected snapshot must retain only in its original'
    new_science['research_memory']['next_step']=dict(action='A new proposed experiment',reason='New authored reasoning')
    new_science['research_memory']['clues'].extend(dict(
        observed_fact='未绑定的证据不能变成已接受的观察。',
        applicability='Only this initialization',limited_negative='No gain in this condition',
        evidence=[dict(ref=f'missing-{index}.json',relation='opposes',note='Missing counterevidence')])
        for index in range(diagnostic_count))
    old_ref=prior['candidate_memory']['source']['original']
    new_ref='inputs/history/nodes/002/scientific-original.json'
    originals={old_ref:(json.dumps(old_science,ensure_ascii=False,indent=2)+'\n').encode(),
        new_ref:(json.dumps(new_science,ensure_ascii=False,indent=2)+'\n').encode()}
    for reference,raw in originals.items():
        path=tmp_path/'authored-originals'/reference
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    memory=new_science['research_memory']
    facts=dict(candidates={json.dumps(row['candidate'],ensure_ascii=False,sort_keys=True):row['candidate']
        for row in memory['candidates']},references={f'inputs/history/observation-{index}.json':f'inputs/history/observation-{index}.json'
            for index in range(1,5)})
    def no_read(*args,**kwargs):raise AssertionError('Memory projections must reuse produced facts')
    monkeypatch.setattr(lineage.c,'read',no_read)
    navigation=lineage.research_navigation(prior,dict(role='W',step=2,research_strategy_version=3),new_science,
        node_path='nodes/002',memory_facts=facts)
    retained=research_memory.expand(navigation['candidate_memory'])
    assert retained['question']==prior['candidate_memory']['question']
    assert retained['next_step']==prior['candidate_memory']['next_step']
    assert retained['candidates']==prior['candidate_memory']['candidates']
    assert retained['clues']==prior['candidate_memory']['clues']
    handoff=lineage.research_preview(navigation)
    base={key:deepcopy(value) for key,value in job['history']['view'].items() if key!='research_preview'}
    shared=lineage.bounded_brief(base,research_preview=handoff)
    preview=shared['research_preview']
    assert _size(shared)<=history.MAX_HANDOFF_PREVIEW_BYTES
    assert _size({key:value for key,value in shared.items() if key!='research_preview'})<=history.MAX_BRIEF_BYTES
    assert preview['memory_source']['original']==old_ref
    assert preview['update_source']['original']==new_ref
    assert preview['scientific_summary'] is None and preview['omitted_summary']==1
    assert preview['question']==retained['question'] and preview['omitted_question']==0
    assert preview['next_step']==retained['next_step'] and preview['omitted_next_step']==0
    assert preview['clues']==retained['clues'] and preview['omitted_clues']==0
    assert len(preview['update_diagnostics'])+preview['omitted_update_diagnostics']==diagnostic_count
    assert preview['update_diagnostics']==retained['update_diagnostics'][:1]
    assert preview['omitted_update_diagnostics']==diagnostic_count-1
    # Re-fitting the complete envelope preserves the total diagnostic count and original entrances.
    lineage.bounded_brief(shared)
    assert shared['research_preview']['update_source']==preview['update_source']
    assert len(shared['research_preview']['update_diagnostics'])+shared['research_preview']['omitted_update_diagnostics']==diagnostic_count
    for field in ('question','scientific_summary','next_step','clues'):
        assert shared['research_preview'][field]==preview[field]
    for reference,raw in originals.items():
        assert (tmp_path/'authored-originals'/reference).read_bytes()==raw


@pytest.mark.parametrize('diagnostic_count',[1,300])
@pytest.mark.parametrize('scenario',['first_bad_clue','first_partial_clue','legacy_candidate_partial'])
def test_partial_memory_diagnostics_reach_handoff_without_rejecting_valid_rows(
        constant_prefix_memory_job,tmp_path,monkeypatch,diagnostic_count,scenario):
    _,job,_=constant_prefix_memory_job
    legacy=scenario=='legacy_candidate_partial'
    prior_science=_science(candidates=1,clues=0)
    prior=dict(candidate_memory=_bound_memory(prior_science)) if legacy else {}
    science=_science(candidates=int(legacy),clues=int(scenario=='first_partial_clue'))
    science['summary']='The latest observation preserves its applicability and missing evidence.'
    memory=science['research_memory']
    memory['question']='A new authored question about the current partial projection'
    if legacy:
        memory.pop('clues')
        memory['candidates'][0]['evidence'][0]['relation']='opposes'
        invalid=(dict(_candidate(1),candidate=f'missing-candidate-{index}')
            for index in range(diagnostic_count))
        field='candidates';reason='candidate_original_unavailable'
    else:
        invalid=(dict(observed_fact='An observation needing its complete evidence',
            evidence=[dict(ref=f'missing-{index}.json',relation='opposes',note='Do not drop counterevidence')])
            for index in range(diagnostic_count))
        field='clues';reason='evidence_original_unavailable'
    expected_rows={collection:deepcopy(memory.get(collection,[])) for collection in ('candidates','clues')}
    memory[field].extend(invalid)
    original='inputs/history/nodes/002/scientific-original.json'
    raw=(json.dumps(science,ensure_ascii=False,indent=2)+'\n').encode()
    path=tmp_path/'authored-originals'/original
    path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    before=deepcopy(science)
    identity=_candidate(1)['candidate']
    facts=dict(candidates={json.dumps(identity,ensure_ascii=False,sort_keys=True):identity},
        references={'inputs/history/observation-1.json':'inputs/history/observation-1.json'})
    def no_read(*args,**kwargs):raise AssertionError('Memory projections must reuse produced facts')
    monkeypatch.setattr(lineage.c,'read',no_read)
    navigation=lineage.research_navigation(prior,dict(role='W',step=2,research_strategy_version=3),science,
        node_path='nodes/002',memory_facts=facts)
    retained=research_memory.expand(navigation['candidate_memory'])
    assert science==before and retained['source']['original']==original
    assert retained['question']==memory['question'] and retained['next_step']==memory['next_step']
    assert 'update_diagnostics' not in retained
    assert len(retained['diagnostics'])==diagnostic_count
    for collection in ('candidates','clues'):
        expected=expected_rows[collection]
        assert len(retained[collection])==len(expected)
        for actual,authored in zip(retained[collection],expected):
            assert {key:actual[key] for key in authored}==authored
    base={key:deepcopy(value) for key,value in job['history']['view'].items() if key!='research_preview'}
    shared=lineage.bounded_brief(base,research_preview=lineage.research_preview(navigation))
    preview=deepcopy(shared['research_preview'])
    assert _size(shared)<=history.MAX_HANDOFF_PREVIEW_BYTES
    assert _size({key:value for key,value in shared.items() if key!='research_preview'})<=history.MAX_BRIEF_BYTES
    assert preview['memory_source']==retained['source'] and preview['update_source'] is None
    assert preview['update_diagnostics']==[] and preview['omitted_update_diagnostics']==0
    pointer=f'/research_memory/{field}/{int(scenario!="first_bad_clue")}'
    if not legacy:pointer+='/evidence/0/ref'
    assert preview['diagnostics']==[dict(pointer=pointer,reason=reason)]
    assert preview['omitted_diagnostics']==diagnostic_count-1
    for key,expected in (('scientific_summary',science['summary']),('question',memory['question']),
            ('next_step',memory['next_step']),('candidates',retained['candidates']),('clues',retained['clues'])):
        assert preview[key]==expected
    assert all(preview['omitted_'+key]==0 for key in ('summary','question','next_step','candidates','clues'))
    lineage.bounded_brief(shared)
    assert shared['research_preview']==preview
    assert path.read_bytes()==raw


def test_rejected_update_of_partial_memory_keeps_diagnostic_sources_and_one_representative(
        constant_prefix_memory_job,tmp_path,monkeypatch):
    _,job,_=constant_prefix_memory_job
    first=_science(candidates=1,clues=0)
    first['research_memory'].pop('clues')
    first['research_memory']['candidates'].extend(dict(_candidate(1),candidate=f'missing-candidate-{index}')
        for index in range(300))
    second=_science(candidates=0,clues=1)
    second['research_memory']['question']='This new snapshot must remain only in its original'
    second['research_memory']['clues'].extend(dict(observed_fact='Missing evidence',
        evidence=[dict(ref=f'missing-{index}.json',relation='opposes',note='Preserve the counterevidence')])
        for index in range(300))
    originals={f'inputs/history/nodes/{step:03d}/scientific-original.json':
        (json.dumps(science,ensure_ascii=False,indent=2)+'\n').encode()
        for step,science in enumerate((first,second),1)}
    for reference,raw in originals.items():
        path=tmp_path/'authored-originals'/reference
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    identity=_candidate(1)['candidate']
    facts=dict(candidates={json.dumps(identity,ensure_ascii=False,sort_keys=True):identity},
        references={'inputs/history/observation-1.json':'inputs/history/observation-1.json'})
    def no_read(*args,**kwargs):raise AssertionError('Memory projections must reuse produced facts')
    monkeypatch.setattr(lineage.c,'read',no_read)
    prior=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),first,
        node_path='nodes/001',memory_facts=facts)
    navigation=lineage.research_navigation(prior,dict(role='W',step=2,research_strategy_version=3),second,
        node_path='nodes/002',memory_facts=facts)
    retained=research_memory.expand(navigation['candidate_memory'])
    prior_mem=research_memory.expand(prior['candidate_memory'])
    assert retained['question']==first['research_memory']['question']
    assert retained['candidates']==prior_mem['candidates'] and retained['clues']==[]
    base={key:deepcopy(value) for key,value in job['history']['view'].items() if key!='research_preview'}
    shared=lineage.bounded_brief(base,research_preview=lineage.research_preview(navigation))
    preview=deepcopy(shared['research_preview'])
    assert _size(shared)<=history.MAX_HANDOFF_PREVIEW_BYTES
    assert _size({key:value for key,value in shared.items() if key!='research_preview'})<=history.MAX_BRIEF_BYTES
    assert preview['memory_source']['original']=='inputs/history/nodes/001/scientific-original.json'
    assert preview['update_source']['original']=='inputs/history/nodes/002/scientific-original.json'
    assert preview['update_diagnostics']==[dict(pointer='/research_memory/clues/1/evidence/0/ref',reason='evidence_original_unavailable')]
    assert preview['omitted_update_diagnostics']==299
    assert preview['diagnostics']==[] and preview['omitted_diagnostics']==300
    assert preview['scientific_summary'] is None and preview['omitted_summary']==1
    assert preview['candidates']==retained['candidates'] and preview['omitted_candidates']==0
    lineage.bounded_brief(shared)
    assert shared['research_preview']==preview
    for reference,raw in originals.items():
        assert (tmp_path/'authored-originals'/reference).read_bytes()==raw


def test_failed_empty_navigation_reaches_next_handoff_as_complete_partial_rows(
        constant_prefix_memory_job,tmp_path,monkeypatch):
    _,job,_=constant_prefix_memory_job
    first=dict(summary='The only original is unavailable',limitations=[],research_memory=dict(question='',clues=[
        dict(observed_fact='Unsupported first claim',evidence=[
            dict(ref='missing-first.json',relation='supports',note='Unavailable original')])]))
    second=_science(candidates=0,clues=4)
    second['research_memory']['clues'].append(dict(observed_fact='Claim needing both originals',evidence=[
        dict(ref='inputs/history/observation-1.json',relation='supports',note='Bound support'),
        dict(ref='missing-counterevidence.json',relation='opposes',note='Keep the complete evidence unit')]))
    originals={f'inputs/history/nodes/{step:03d}/scientific-original.json':
        (json.dumps(science,ensure_ascii=False,indent=2)+'\n').encode()
        for step,science in enumerate((first,second),1)}
    for reference,raw in originals.items():
        path=tmp_path/'authored-originals'/reference
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    before=deepcopy((first,second))
    facts=dict(candidates={},references={f'inputs/history/observation-{index}.json':f'inputs/history/observation-{index}.json'
        for index in range(1,5)})
    def no_read(*args,**kwargs):raise AssertionError('Memory projections must reuse produced facts')
    monkeypatch.setattr(lineage.c,'read',no_read)
    prior=lineage.research_navigation({},dict(role='W',step=1,research_strategy_version=3),first,
        node_path='nodes/001',memory_facts=facts)
    prior_mem=research_memory.expand(prior['candidate_memory'])
    assert prior_mem['clues']==[] and prior_mem['diagnostics']
    navigation=lineage.research_navigation(prior,dict(role='W',step=2,research_strategy_version=3),second,
        node_path='nodes/002',memory_facts=facts)
    no_prior=lineage.research_navigation({},dict(role='W',step=2,research_strategy_version=3),second,
        node_path='nodes/002',memory_facts=facts)
    retained=research_memory.expand(navigation['candidate_memory'])
    assert retained==research_memory.expand(no_prior['candidate_memory']) and (first,second)==before
    assert navigation['previous']==prior['current_author']
    new_ref='inputs/history/nodes/002/scientific-original.json'
    assert retained['source']['original']==new_ref and len(retained['clues'])==4
    for index,(row,authored) in enumerate(zip(retained['clues'],second['research_memory']['clues'])):
        assert row==dict(authored,source=dict(retained['source'],pointer=f'/research_memory/clues/{index}'))
    assert retained['diagnostics']==[dict(pointer='/research_memory/clues/4/evidence/1/ref',reason='evidence_original_unavailable')]
    handoff=lineage.research_preview(navigation)
    base={key:deepcopy(value) for key,value in job['history']['view'].items() if key!='research_preview'}
    shared=lineage.bounded_brief(base,research_preview=handoff)
    preview=deepcopy(shared['research_preview'])
    assert _size(shared)<=history.MAX_HANDOFF_PREVIEW_BYTES
    assert _size({key:value for key,value in shared.items() if key!='research_preview'})<=history.MAX_BRIEF_BYTES
    assert preview['memory_source']==retained['source'] and preview['update_source'] is None
    assert preview['diagnostics']==retained['diagnostics'] and preview['omitted_diagnostics']==0
    assert preview['update_diagnostics']==[] and preview['omitted_update_diagnostics']==0
    assert preview['scientific_summary'] is None and preview['omitted_summary']==1
    assert preview['current_understanding'] is None and preview['omitted_understanding']==1
    assert len(preview['limitations'])+preview['omitted_limitations']==len(second['limitations'])
    assert all(text in second['limitations'] for text in preview['limitations'])
    for field,expected in (('question',second['research_memory']['question']),
            ('next_step',second['research_memory']['next_step']),('clues',retained['clues'])):
        assert preview[field]==expected
    assert all(preview['omitted_'+field]==0 for field in ('question','next_step','clues'))
    compact=research_memory.fit_preview(handoff,max_bytes=4096)
    assert _size(compact)<=4096 and compact['memory_source']==retained['source']
    assert compact['diagnostics']==retained['diagnostics'] and compact['omitted_diagnostics']==0
    assert len(compact['clues'])+compact['omitted_clues']==4
    assert all(row in retained['clues'] for row in compact['clues'])
    lineage.bounded_brief(shared)
    assert shared['research_preview']==preview
    for reference,raw in originals.items():
        assert (tmp_path/'authored-originals'/reference).read_bytes()==raw
