"""Candidate-independent W clues use existing exact-original navigation."""
import copy
from pathlib import Path

import pytest

from scidiscovery.research_loop import accepted_prefix, contracts as c, lineage, research_memory
from test_research_memory import constant_prefix_memory_job, memory_facts, selected_memory


def clue_memory(reference='inputs/history/observation.json'):
    return dict(question='Which representation is worth investigating?',clues=[dict(
        observed_fact='The optimizer stopped before a candidate was evaluated',
        applicability='Zero initialization with the current optimizer',
        limited_negative='This setup supplied no evidence for a candidate comparison',
        open_question='Does a different initialization permit evaluation?',
        evidence=[dict(ref=reference,relation='unknown',note='Observed pre-evaluation stop')])])


def project(value, **kwargs):
    return research_memory.project(value,candidates={},references={
        'inputs/history/observation.json':'inputs/history/observation.json'},
        source=dict(original='inputs/history/first-science.json'),**kwargs)


def test_clues_precede_candidates_without_inventing_a_candidate_or_verdict():
    value=clue_memory();before=copy.deepcopy(value)
    result=project(value)
    assert value==before and result['diagnostics']==[] and result['candidates']==[]
    row=result['clues'][0]
    assert {key:row[key] for key in value['clues'][0]}==value['clues'][0]
    assert row['source']['pointer']=='/research_memory/clues/0'
    assert set(row)==set(value['clues'][0])|{'source'}
    assert 'ranking' not in result and 'qualified' not in result and 'mechanism' not in row


@pytest.mark.parametrize('statement',[
    dict(observed_fact='A structural pattern appeared'),
    dict(open_question='Would another representation preserve the pattern?'),
    dict(limited_negative='No improvement in this adaptive split',applicability='Current split and initialization'),
])
def test_clues_need_only_the_selected_claim_and_exact_evidence(statement):
    value=clue_memory();value['clues'][0]={**statement,'evidence':value['clues'][0]['evidence']}
    assert project(value)['diagnostics']==[]


@pytest.mark.parametrize('replacement,reason',[
    (dict(limited_negative='No signal',evidence=[dict(ref='inputs/history/observation.json',relation='opposes',note='This setup')]),'invalid_clue_memory_shape'),
    (dict(observed_fact='A pattern',evidence=[]),'invalid_evidence_memory_shape'),
    (dict(observed_fact='A pattern',evidence=[dict(ref='missing.json',relation='supports',note='Not bound')]),'evidence_original_unavailable'),
    (dict(applicability='Current split',evidence=[]),'invalid_clue_memory_shape'),
])
def test_unbound_or_unscoped_clues_remain_only_in_authored_original(replacement,reason):
    value=clue_memory();value['clues']=[replacement];before=copy.deepcopy(value)
    result=project(value)
    assert value==before and result['clues']==[] and result['candidates']==[]
    assert result['diagnostics']==[dict(pointer='/research_memory/clues/0',reason=reason)]


def test_clues_survive_h_a_advice_and_a_new_w_context():
    job=dict(role='W',step=1,research_strategy_version=3)
    navigation=lineage.research_navigation({},job,
        dict(summary='Diagnostic observation',limitations=[],research_memory=clue_memory()),
        node_path='nodes/001',memory_facts=dict(candidates={},references={
            'inputs/history/observation.json':'inputs/history/observation.json'}))
    original=copy.deepcopy(navigation['candidate_memory'])
    for step,role in enumerate(['H','A','W'],2):
        navigation=lineage.research_navigation(navigation,
            dict(role=role,step=step,research_strategy_version=3,purpose='worker_consultation'),
            dict(summary='Returned advice',limitations=[]),node_path=f'nodes/{step:03d}')
        assert navigation['candidate_memory']==original


def test_partial_malformed_update_cannot_erase_prior_usable_clues():
    prior=dict(candidate_memory=project(clue_memory()))
    update=clue_memory();update['clues'][0]['observed_fact']='A later observation'
    update['clues'].append(dict(observed_fact='Missing original'))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=dict(original='later.json'),
        facts=dict(candidates={},references={'inputs/history/observation.json':'inputs/history/observation.json'}))
    assert result['clues']==prior['candidate_memory']['clues']
    assert result['source']==prior['candidate_memory']['source']
    assert result['update_diagnostics'][0]['pointer']=='/research_memory/clues/1'


def test_unavailable_candidate_does_not_suppress_new_bound_clue_snapshot():
    prior=dict(candidate_memory=project(clue_memory()))
    prior['candidate_memory']['next_step']=dict(action='Read the old observation',reason='Old reasoning')
    update=dict(selected_memory(),clues=clue_memory()['clues'])
    update['question']='Which new observation changes the next experiment?'
    update['clues'][0]['observed_fact']='A newly authored observation with its original wording'
    update['next_step']=dict(action='Read the new observation',reason='New authored reasoning')
    update['candidates'][0]['open_question']='A newly authored candidate question'
    update['candidates'].append(dict(update['candidates'][0],candidate='unavailable-candidate'))
    before=copy.deepcopy((prior,update));source=dict(original='new-memory.json')
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=source,facts=memory_facts())
    assert (prior,update)==before
    assert result['source']==source and result['question']==update['question']
    assert result['next_step']==update['next_step']
    assert result['clues']==[dict(update['clues'][0],source=dict(source,pointer='/research_memory/clues/0'))]
    assert result['candidates']==[dict(update['candidates'][0],source=dict(source,pointer='/research_memory/candidates/0'))]
    assert result['diagnostics']==[dict(pointer='/research_memory/candidates/1',reason='candidate_original_unavailable')]
    assert 'update_diagnostics' not in result and 'update_source' not in result
    preview=research_memory.preview({},memory=result,source=source)
    assert preview['clues']==result['clues'] and preview['memory_source']==source
    assert preview['diagnostics']==result['diagnostics']


@pytest.mark.parametrize('changed,extra_diagnostics',[
    ('candidate_shape',[dict(pointer='/research_memory/candidates/1',reason='invalid_candidate_memory_shape')]),
    ('candidate_evidence',[dict(pointer='/research_memory/candidates/1',reason='evidence_original_unavailable')]),
    ('clue_shape',[dict(pointer='/research_memory/clues/1',reason='invalid_clue_memory_shape')]),
    ('clue_evidence',[dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable')]),
    ('next_step',[dict(pointer='/research_memory/next_step',reason='invalid_next_step_shape')]),
    ('duplicate_candidate',[dict(pointer='/research_memory/candidates/2',reason='duplicate_exact_candidate')]),
    ('empty_clues',[]),
    ('absent_clues',[]),
])
def test_unavailable_candidate_keeps_fallback_for_other_errors_or_no_new_clues(changed,extra_diagnostics):
    prior=dict(candidate_memory=project(clue_memory()))
    update=dict(clue_memory(),candidates=[dict(selected_memory()['candidates'][0],candidate='unavailable-candidate')])
    update['clues'][0]['observed_fact']='New observation must not replace the prior snapshot'
    if changed=='candidate_shape':update['candidates'].append(dict(candidate='unavailable-candidate'))
    elif changed=='candidate_evidence':
        update['candidates'].append(dict(selected_memory()['candidates'][0],evidence=[
            dict(ref='missing.json',relation='opposes',note='Unavailable counterevidence')]))
    elif changed=='clue_shape':update['clues'].append(dict(applicability='Missing scientific statement'))
    elif changed=='clue_evidence':update['clues'][0]['evidence'][0]['ref']='missing.json'
    elif changed=='next_step':update['next_step']=dict(action='Incomplete proposal')
    elif changed=='duplicate_candidate':update['candidates'].extend(selected_memory()['candidates']*2)
    elif changed=='empty_clues':update['clues']=[]
    elif changed=='absent_clues':update.pop('clues')
    before=copy.deepcopy((prior,update));source=dict(original='rejected-memory.json')
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=source,facts=memory_facts())
    diagnostics=[dict(pointer='/research_memory/candidates/0',reason='candidate_original_unavailable')]
    if changed=='next_step':diagnostics=extra_diagnostics+diagnostics
    else:diagnostics+=extra_diagnostics
    assert (prior,update)==before
    assert result==dict(prior['candidate_memory'],update_source=source,update_diagnostics=diagnostics)


@pytest.mark.parametrize('evidence',[
    [dict(ref='missing.json',relation='supports',note='The only claimed original is unavailable')],
    [dict(ref='missing.json',relation='opposes',note='The only counterevidence is unavailable')],
    [dict(ref='inputs/history/observation.json',relation='supports',note='One bound original'),
     dict(ref='missing.json',relation='opposes',note='Do not discard the opposing original')],
])
def test_rejected_clue_snapshot_is_visible_without_mixing_new_claims_with_old_memory(evidence):
    prior=dict(candidate_memory=project(clue_memory()))
    prior['candidate_memory']['next_step']=dict(action='Read the prior observation',reason='The old question remains unresolved')
    update=clue_memory();update['question']='A new question in the rejected snapshot'
    update['next_step']=dict(action='Try the new proposal',reason='New authored reasoning')
    update['clues'][0]['observed_fact']='A valid new observation'
    update['clues'].append(dict(observed_fact='Claim requiring all authored evidence',
        applicability='This initialization only',limited_negative='No gain under this condition',evidence=evidence))
    before=copy.deepcopy(update)
    projected=project(update)
    assert len(projected['clues'])==1
    assert projected['clues'][0]['observed_fact']=='A valid new observation'
    source=dict(original='inputs/history/later-scientific-original.json')
    retained=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=source,
        facts=dict(candidates={},references={'inputs/history/observation.json':'inputs/history/observation.json'}))
    preview=research_memory.fit_preview(research_memory.preview(dict(summary='A new authored summary',limitations=[]),
        memory=retained,source=source),max_bytes=4096)
    assert update==before
    for field in ('question','next_step','clues'):
        assert preview[field]==prior['candidate_memory'][field]
    assert preview['memory_source']==prior['candidate_memory']['source']
    assert preview['update_source']==source
    assert preview['update_diagnostics']==[dict(pointer='/research_memory/clues/1',reason='evidence_original_unavailable')]
    assert preview['omitted_update_diagnostics']==0


def test_missing_memory_facts_exposes_rejected_original_with_and_without_prior_memory():
    source=dict(original='inputs/history/new-scientific-original.json')
    for prior in ({},dict(candidate_memory=project(clue_memory()))):
        retained=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
            dict(research_memory=clue_memory()),source=source,facts=None)
        preview=research_memory.preview({},memory=retained,source=source)
        assert preview['update_source']==source
        assert preview['update_diagnostics']==[dict(pointer='/research_memory',reason='accepted_memory_facts_unavailable')]
        if prior:
            assert preview['memory_source']==prior['candidate_memory']['source']
        else:
            assert preview['memory_source'] is None


def test_invalid_first_clue_has_no_old_snapshot_or_unsupported_claim_to_retain():
    value=clue_memory('missing.json')
    source=dict(original='inputs/history/first-scientific-original.json')
    memory=research_memory.retain({},dict(role='W',research_strategy_version=3),
        dict(research_memory=value),source=source,facts=dict(candidates={},references={}))
    assert memory['question']==value['question'] and memory['source']==source
    assert memory['clues']==[]
    assert memory['diagnostics']==[dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable')]
    preview=research_memory.preview({},memory=memory,source=source)
    assert preview['clues']==[] and preview['update_source'] is None
    assert preview['memory_source']==source and preview['diagnostics']==memory['diagnostics']
    assert preview['omitted_diagnostics']==0


def mixed_clue_memory():
    value=clue_memory()
    value['clues']=[dict(copy.deepcopy(value['clues'][0]),observed_fact=f'Bound observation {index}')
        for index in range(4)]
    value['clues'].append(dict(observed_fact='Claim requiring both originals',evidence=[
        dict(ref='inputs/history/observation.json',relation='supports',note='Bound support'),
        dict(ref='missing.json',relation='opposes',note='Unavailable counterevidence must not be removed')]))
    return value


@pytest.mark.parametrize('failed_value,use_facts',[
    (dict(clue_memory('missing.json'),question=''),True),
    (dict(clue_memory('missing.json'),question=' \t',next_step=dict(action='Incomplete proposal')),True),
    (dict(question='',next_step=dict(action='Incomplete proposal')),True),
    (dict(selected_memory(),question='',candidates=[
        dict(selected_memory()['candidates'][0],candidate='missing-candidate')]),True),
    (dict(clues=clue_memory('missing.json')['clues']),True),
    (clue_memory(),False),
],ids=['clue_diag','blank_question_bad_next_step','only_bad_next_step','candidate_diag','malformed_shape','missing_facts'])
def test_failed_empty_navigation_allows_the_same_complete_partial_rows_as_no_prior(failed_value,use_facts):
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    previous=research_memory.retain({},job,dict(research_memory=failed_value),
        source=dict(original='W1.json'),facts=facts if use_facts else None)
    assert (previous.get('diagnostics') or previous.get('source') is None)
    assert not previous['candidates'] and not previous.get('clues')
    update=mixed_clue_memory();before=copy.deepcopy((previous,update))
    source=dict(original='W2.json')
    retained=research_memory.retain(dict(candidate_memory=previous),job,dict(research_memory=update),
        source=source,facts=facts)
    first=research_memory.retain({},job,dict(research_memory=update),source=source,facts=facts)
    assert (previous,update)==before and retained==first
    assert retained['source']==source and retained['question']==update['question']
    assert retained['diagnostics']==[dict(pointer='/research_memory/clues/4',reason='evidence_original_unavailable')]
    assert 'update_source' not in retained and 'update_diagnostics' not in retained
    assert len(retained['clues'])==4 and retained['candidates']==[]
    for index,(row,authored) in enumerate(zip(retained['clues'],update['clues'])):
        assert row==dict(authored,source=dict(source,pointer=f'/research_memory/clues/{index}'))
    preview=research_memory.preview({},memory=retained,source=source)
    assert preview['clues']==retained['clues'] and preview['memory_source']==source
    assert preview['diagnostics']==retained['diagnostics'] and preview['omitted_diagnostics']==0
    partial_candidates=dict(selected_memory(),clues=clue_memory('missing.json')['clues'])
    assert (research_memory.retain(dict(candidate_memory=previous),job,dict(research_memory=partial_candidates),
        source=source,facts=facts)
        == research_memory.retain({},job,dict(research_memory=partial_candidates),source=source,facts=facts))


@pytest.mark.parametrize('value',[
    dict(clue_memory('missing.json'),question='An unresolved authored question'),
    dict(clue_memory('missing.json'),question='',next_step=dict(action='Read the originals',reason='Resolve the missing evidence')),
    dict(selected_memory(),question=''),
    dict(clue_memory(),question=''),
    dict(selected_memory(),question='',clues=clue_memory('missing.json')['clues']),
    dict(mixed_clue_memory(),question=''),
    dict(question='',candidates=[],clues=[]),
],ids=['question','next_step','candidate','clue','partial_candidate','partial_clues','intentional_empty'])
def test_authored_navigation_and_clean_empty_snapshot_still_supply_whole_snapshot_fallback(value):
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    previous=research_memory.retain({},job,dict(research_memory=value),source=dict(original='W1.json'),facts=facts)
    before=copy.deepcopy(previous);source=dict(original='W2.json')
    for update,expected_diag in (
            (mixed_clue_memory(),dict(pointer='/research_memory/clues/4',reason='evidence_original_unavailable')),
            (dict(selected_memory(),clues=clue_memory('missing.json')['clues']),
                dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable'))):
        retained=research_memory.retain(dict(candidate_memory=previous),job,dict(research_memory=update),
            source=source,facts=facts)
        assert previous==before
        assert retained==dict(previous,update_source=source,update_diagnostics=[expected_diag])


@pytest.mark.parametrize('rejected,rejected_facts',[
    (clue_memory(),None),
    ('bad-shape',memory_facts()),
    (clue_memory('missing.json'),memory_facts()),
],ids=['missing_facts','malformed_shape','invalid_rows'])
def test_rejected_intermediate_update_never_turns_intentional_clear_into_failed_empty_shell(rejected,rejected_facts):
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    cleared=research_memory.retain({},job,dict(research_memory=dict(question='',candidates=[],clues=[])),
        source=dict(original='W1-clear.json'),facts=facts)
    after_reject=research_memory.retain(dict(candidate_memory=cleared),job,dict(research_memory=rejected),
        source=dict(original='W2-rejected.json'),facts=rejected_facts)
    assert after_reject['source']==dict(original='W1-clear.json') and after_reject['update_diagnostics']
    retained=research_memory.retain(dict(candidate_memory=after_reject),job,dict(research_memory=mixed_clue_memory()),
        source=dict(original='W3-partial.json'),facts=facts)
    assert retained==dict(cleared,update_source=dict(original='W3-partial.json'),update_diagnostics=[
        dict(pointer='/research_memory/clues/4',reason='evidence_original_unavailable')])
    for initial_facts in (facts,None):
        empty_shell=research_memory.retain({},job,
            dict(research_memory=dict(clue_memory('missing.json'),question='')),
            source=dict(original='W1-failed.json'),facts=initial_facts)
        still_empty=research_memory.retain(dict(candidate_memory=empty_shell),job,dict(research_memory=rejected),
            source=dict(original='W2-rejected.json'),facts=rejected_facts)
        recovered=research_memory.retain(dict(candidate_memory=still_empty),job,
            dict(research_memory=mixed_clue_memory()),source=dict(original='W3-partial.json'),facts=facts)
        assert recovered==research_memory.retain({},job,dict(research_memory=mixed_clue_memory()),
            source=dict(original='W3-partial.json'),facts=facts)


@pytest.mark.parametrize('update,facts,diagnostic',[
    (mixed_clue_memory(),None,dict(pointer='/research_memory',reason='accepted_memory_facts_unavailable')),
    (dict(question='Malformed top level',clues=None),memory_facts(),
        dict(pointer='/research_memory',reason='invalid_memory_shape')),
    (clue_memory('missing.json'),memory_facts(),
        dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable')),
    (dict(question='Counterevidence stays indivisible',clues=[mixed_clue_memory()['clues'][4]]),memory_facts(),
        dict(pointer='/research_memory/clues/0',reason='evidence_original_unavailable')),
])
@pytest.mark.parametrize('initial_facts',[memory_facts(),None],ids=['projected_diag','unprojected_missing_facts'])
def test_failed_empty_navigation_still_falls_back_without_complete_new_rows(update,facts,diagnostic,initial_facts):
    job=dict(role='W',research_strategy_version=3)
    previous=research_memory.retain({},job,dict(research_memory=dict(clue_memory('missing.json'),question='')),
        source=dict(original='W1.json'),facts=initial_facts)
    source=dict(original='W2.json')
    retained=research_memory.retain(dict(candidate_memory=previous),job,dict(research_memory=update),
        source=source,facts=facts)
    assert retained==dict(previous,update_source=source,update_diagnostics=[diagnostic])


@pytest.mark.parametrize('update',[clue_memory(),dict(question='',candidates=[],clues=[])],ids=['valid_rows','clear'])
def test_valid_snapshot_still_replaces_failed_empty_navigation(update):
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    previous=research_memory.retain({},job,dict(research_memory=dict(clue_memory('missing.json'),question='')),
        source=dict(original='W1.json'),facts=facts)
    source=dict(original='W2.json')
    retained=research_memory.retain(dict(candidate_memory=previous),job,dict(research_memory=update),source=source,facts=facts)
    assert retained==research_memory.retain({},job,dict(research_memory=update),source=source,facts=facts)
    assert retained['source']==source and retained['diagnostics']==[]


@pytest.mark.parametrize('job,payload',[
    (dict(role='W',research_strategy_version=3),{}),
    (dict(role='W',research_strategy_version=3),dict(research_memory=None)),
    (dict(role='H',research_strategy_version=3),dict(research_memory=mixed_clue_memory())),
    (dict(role='A',research_strategy_version=3),dict(research_memory=mixed_clue_memory())),
    (dict(role='W',research_strategy_version=2),dict(research_memory=mixed_clue_memory())),
])
def test_no_worker_snapshot_update_preserves_failed_empty_navigation(job,payload):
    previous=research_memory.retain({},dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(clue_memory('missing.json'),question='')),
        source=dict(original='W1.json'),facts=memory_facts())
    retained=research_memory.retain(dict(candidate_memory=previous),job,payload,source=dict(original='W2.json'),facts=None)
    assert retained==previous and retained is not previous


def test_clue_original_binding_uses_prefix_metadata_without_candidate_or_science_reads(constant_prefix_memory_job,monkeypatch):
    root,job,original=constant_prefix_memory_job
    value=clue_memory(original)
    read=c.read
    def metadata_only(path):
        assert Path(path).name not in {'science.json','scientific-original.json'}
        return read(path)
    def no_candidate(*args,**kwargs):raise AssertionError('Clues need no candidate lookup')
    monkeypatch.setattr(c,'read',metadata_only)
    monkeypatch.setattr(accepted_prefix,'candidate',no_candidate)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None)
    assert facts['candidates']=={} and facts['references'][original]==original
    memory=research_memory.project(value,**facts,source=dict(original='new-science.json'))
    def no_reload(*args,**kwargs):raise AssertionError('Reuse accepted clue reference facts')
    monkeypatch.setattr(accepted_prefix,'member',no_reload)
    reused=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None,prior=dict(candidate_memory=memory))
    assert reused==facts


def test_prefix_bound_new_clues_publish_after_unavailable_candidate_with_prior_clues(constant_prefix_memory_job):
    root,job,original=constant_prefix_memory_job
    value=clue_memory(original)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None)
    prior=lineage.research_navigation({},dict(job,step=2),
        dict(summary='Prior observation',limitations=[],research_memory=value),
        node_path='nodes/002',memory_facts=facts)
    update=dict(selected_memory(),clues=clue_memory(original)['clues'])
    update['question']='Does the new observation change the next experiment?'
    update['clues'][0]['observed_fact']='New claim from an exact prefix-bound original'
    before=copy.deepcopy((prior,update))
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=update),dict(materials=[]),None,prior=prior)
    assert facts['candidates']=={} and facts['references'][original]==original
    navigation=lineage.research_navigation(prior,job,
        dict(summary='New observation',limitations=[],research_memory=update),
        node_path='nodes/003',memory_facts=facts)
    memory=research_memory.expand(navigation['candidate_memory'])
    assert (prior,update)==before
    assert memory['source']['source_step']==3 and memory['question']==update['question']
    assert memory['clues']==[dict(update['clues'][0],
        source=dict(memory['source'],pointer='/research_memory/clues/0'))]
    assert memory['candidates']==[]
    assert memory['diagnostics']==[dict(pointer='/research_memory/candidates/0',reason='candidate_original_unavailable')]
    assert 'update_source' not in memory and 'update_diagnostics' not in memory


def test_clues_and_existing_candidate_shapes_can_be_explicitly_cleared():
    prior=dict(candidate_memory=project(clue_memory()))
    result=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Reconsider',candidates=[])),source=dict(original='later.json'),
        facts=dict(candidates={},references={}))
    assert result['candidates']==[] and result['clues']==[] and result['diagnostics']==[]
    assert len(result['retained_negatives'])==1
    cleared=research_memory.retain(prior,dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='',candidates=[],clues=[])),source=dict(original='clear.json'),
        facts=dict(candidates={},references={}))
    assert cleared['candidates']==[] and cleared['clues']==[] and 'retained_negatives' not in cleared


def test_retained_negatives_carry_omitted_limited_negatives_across_replacements_with_bounds():
    job=dict(role='W',research_strategy_version=3)
    facts=memory_facts()
    ref='inputs/history/observation.json'
    first=research_memory.retain({},job,dict(research_memory=dict(
        question='First pass',
        clues=[
            dict(observed_fact='Routine observation',evidence=[dict(ref=ref,relation='supports',note='Baseline check')]),
            dict(limited_negative='Method A diverged at dt=1e-2',applicability='coarse mesh only',
                evidence=[dict(ref=ref,relation='opposes',note='Divergence trace')]),
        ])),source=dict(original='W1.json'),facts=facts)
    assert 'retained_negatives' not in first
    second=research_memory.retain(dict(candidate_memory=first),job,dict(research_memory=dict(
        question='Second pass',
        clues=[dict(observed_fact='Method B converged',evidence=[dict(ref=ref,relation='supports',note='Converged check')])])),
        source=dict(original='W2.json'),facts=facts)
    assert len(second['retained_negatives'])==1
    assert second['retained_negatives'][0]['limited_negative']=='Method A diverged at dt=1e-2'
    assert second['retained_negatives'][0]['source']==dict(original='W1.json',pointer='/research_memory/clues/1')
    # Re-stating the same limited_negative in active clues deduplicates it out of retained_negatives.
    reasserted=research_memory.retain(dict(candidate_memory=second),job,dict(research_memory=dict(
        question='Third pass',
        clues=[dict(limited_negative='Method A diverged at dt=1e-2',applicability='coarse mesh only',
            evidence=[dict(ref=ref,relation='opposes',note='Divergence trace')])])),
        source=dict(original='W3.json'),facts=facts)
    assert 'retained_negatives' not in reasserted
    # Overflow past MAX_RETAINED_NEGATIVES keeps the newest bounded rows and records omission count.
    current=second
    for idx in range(research_memory.MAX_RETAINED_NEGATIVES+2):
        current=research_memory.retain(dict(candidate_memory=current),job,dict(research_memory=dict(
            question=f'Pass {idx}',
            clues=[dict(limited_negative=f'Failed variant {idx}',applicability=f'scope {idx}',
                evidence=[dict(ref=ref,relation='opposes',note=f'Failure note {idx}')])])),
            source=dict(original=f'W{idx+4}.json'),facts=facts)
    assert len(current['retained_negatives'])==research_memory.MAX_RETAINED_NEGATIVES
    assert current['omitted_retained_negatives']==2
    assert current['retained_negatives'][-1]['limited_negative']==f'Failed variant {research_memory.MAX_RETAINED_NEGATIVES}'
    # Compact/expand round-trip preserves retained_negatives and their original source.
    assert research_memory.expand(research_memory.compact(current))==current
    # Preview exposes retained_negatives and accounts for omissions under tight budgets.
    preview=research_memory.preview(dict(summary='S',scientific_result='R',limitations=[]),
        memory=current,source=dict(original='W-latest.json'))
    assert len(preview['retained_negatives'])==research_memory.MAX_RETAINED_NEGATIVES
    assert preview['omitted_retained_negatives']==2
    fitted=research_memory.fit_preview(preview,max_bytes=1200)
    assert fitted['omitted_retained_negatives']>=2


def _two_negative_snapshot():
    value=clue_memory()
    value['clues'].append(dict(limited_negative='A second configuration failed',
        applicability='The second initialization only',evidence=copy.deepcopy(value['clues'][0]['evidence'])))
    return research_memory.retain({},dict(role='W',research_strategy_version=3),
        dict(research_memory=value),source=dict(original='W1.json'),facts=memory_facts())


def _negative_correction(previous):
    target=(previous['clues'] or previous['retained_negatives'])[0]['source']
    return dict(question='Correct one earlier negative',clues=[dict(
        observed_fact='The original failure was caused by a corrected input',
        applicability='The repaired initialization only',
        supersedes={key:target[key] for key in ('original','pointer')},
        evidence=[dict(ref='inputs/history/observation.json',relation='supports',note='Corrected diagnostic evidence')])])


@pytest.mark.parametrize('retained',[False,True],ids=['active_target','retained_target'])
def test_exact_authored_correction_closes_one_negative_and_preserves_other_history(retained):
    previous=_two_negative_snapshot();original_rows=copy.deepcopy(previous['clues'])
    if retained:
        previous=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
            dict(research_memory=dict(question='Another check',clues=[])),
            source=dict(original='W1b.json'),facts=memory_facts())
    update=_negative_correction(previous)
    before=copy.deepcopy((previous,update));source=dict(original='W2-correction.json')
    corrected=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=source,facts=memory_facts())
    correction_source=dict(source,pointer='/research_memory/clues/0')
    assert (previous,update)==before and corrected['diagnostics']==[]
    assert corrected['clues']==[dict(update['clues'][0],source=correction_source)]
    assert corrected['retained_negatives']==[
        dict(original_rows[0],superseded_by=correction_source),original_rows[1]]
    assert research_memory.expand(research_memory.compact(corrected))==corrected
    next_memory=research_memory.retain(dict(candidate_memory=corrected),dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Follow the repaired input',clues=[])),
        source=dict(original='W3.json'),facts=memory_facts())
    assert next_memory['retained_negatives']==corrected['retained_negatives']
    preview=research_memory.preview({},memory=next_memory,source=dict(original='W3.json'))
    assert preview['retained_negatives']==corrected['retained_negatives']
    assert 'not active negatives' in preview['interpretation']
    cleared=research_memory.retain(dict(candidate_memory=next_memory),dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='',clues=[])),source=dict(original='W4.json'),facts=memory_facts())
    assert 'retained_negatives' not in cleared


def test_repeated_correction_keeps_new_work_and_original_correction_identity():
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    previous=_two_negative_snapshot();update=_negative_correction(previous)
    corrected=research_memory.retain(dict(candidate_memory=previous),job,
        dict(research_memory=update),source=dict(original='W2-correction.json'),facts=facts)
    original_history=copy.deepcopy(corrected['retained_negatives'])
    # New work precedes the repeated correction, changing its current pointer.
    update['question']='A complete new working snapshot'
    update['clues'].insert(0,dict(observed_fact='A new independent observation',
        evidence=copy.deepcopy(update['clues'][0]['evidence'])))
    before=copy.deepcopy((corrected,update))
    for step in (3,4):
        result=research_memory.retain(dict(candidate_memory=corrected),job,
            dict(research_memory=update),source=dict(original=f'W{step}.json'),facts=facts)
        assert result['diagnostics']==[] and 'update_diagnostics' not in result
        assert result['question']==update['question']
        assert [{key:value for key,value in row.items() if key!='source'} for row in result['clues']]==update['clues']
        assert result['clues'][1]['source']==dict(original=f'W{step}.json',pointer='/research_memory/clues/1')
        assert result['retained_negatives']==original_history
        if step==3:assert (corrected,update)==before
        corrected=research_memory.expand(research_memory.compact(result))


@pytest.mark.parametrize('changed',['claim','applicability','evidence','no_active_correction'])
def test_conflicting_second_correction_cannot_replace_the_prior_snapshot(changed):
    job=dict(role='W',research_strategy_version=3);facts=memory_facts()
    previous=_two_negative_snapshot();update=_negative_correction(previous)
    corrected=research_memory.retain(dict(candidate_memory=previous),job,
        dict(research_memory=update),source=dict(original='W2.json'),facts=facts)
    if changed=='claim':update['clues'][0]['observed_fact']='A different correction'
    elif changed=='applicability':update['clues'][0]['applicability']='Different conditions'
    elif changed=='evidence':update['clues'][0]['evidence'][0]['note']='A different evidence claim'
    else:
        corrected=research_memory.retain(dict(candidate_memory=corrected),job,
            dict(research_memory=dict(question='Correction omitted from active memory',clues=[])),
            source=dict(original='W2b.json'),facts=facts)
    result=research_memory.retain(dict(candidate_memory=corrected),job,
        dict(research_memory=update),source=dict(original='W3-rejected.json'),facts=facts)
    assert result==dict(corrected,update_source=dict(original='W3-rejected.json'),update_diagnostics=[
        dict(pointer='/research_memory/clues/0',reason='conflicting_negative_correction')])


@pytest.mark.parametrize('changed,reason',[
    ('original','negative_original_unavailable'),('pointer','negative_original_unavailable'),
    ('shape','invalid_negative_correction_shape'),('evidence','evidence_original_unavailable'),
    ('no_evidence','invalid_evidence_memory_shape'),('duplicate','duplicate_negative_correction'),
])
def test_invalid_correction_keeps_entire_prior_snapshot(changed,reason):
    previous=_two_negative_snapshot();update=_negative_correction(previous)
    if changed=='original':update['clues'][0]['supersedes']['original']='other-W1.json'
    elif changed=='pointer':update['clues'][0]['supersedes']['pointer']='/research_memory/clues/9'
    elif changed=='shape':update['clues'][0]['supersedes']['science']='W1.json'
    elif changed=='evidence':update['clues'][0]['evidence'][0]['ref']='missing.json'
    elif changed=='no_evidence':update['clues'][0]['evidence']=[]
    elif changed=='duplicate':update['clues'].append(copy.deepcopy(update['clues'][0]))
    before=copy.deepcopy((previous,update));source=dict(original='W2-rejected.json')
    result=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=source,facts=memory_facts())
    assert (previous,update)==before
    assert result==dict(previous,update_source=source,update_diagnostics=[
        dict(pointer='/research_memory/clues/'+('1' if changed=='duplicate' else '0'),reason=reason)])


def test_correction_without_exact_prior_negative_is_not_published_as_an_active_claim():
    update=_negative_correction(_two_negative_snapshot())
    result=research_memory.retain({},dict(role='W',research_strategy_version=3),
        dict(research_memory=update),source=dict(original='W2.json'),facts=memory_facts())
    assert result['clues']==[] and 'retained_negatives' not in result
    assert result['diagnostics']==[dict(pointer='/research_memory/clues/0',reason='negative_original_unavailable')]


@pytest.mark.parametrize('omitted',[None,-1,'unknown',False])
def test_unknown_retained_negative_coverage_stays_unknown_through_preview_and_replacement(omitted):
    previous=_two_negative_snapshot();previous['omitted_retained_negatives']=omitted
    result=research_memory.retain(dict(candidate_memory=previous),dict(role='W',research_strategy_version=3),
        dict(research_memory=dict(question='Next check',clues=[])),source=dict(original='W2.json'),facts=memory_facts())
    assert result['omitted_retained_negatives'] is None
    preview=research_memory.preview({},memory=result,source=dict(original='W2.json'))
    assert preview['omitted_retained_negatives'] is None
    fitted=research_memory.with_preview_rows(preview,[])
    assert fitted['retained_negatives']==[] and fitted['omitted_retained_negatives'] is None


def test_retained_negative_evidence_refs_reuse_accepted_prefix_facts(constant_prefix_memory_job,monkeypatch):
    root,job,original=constant_prefix_memory_job
    value=clue_memory(original)
    facts=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None)
    prior_mem=research_memory.retain({},job,dict(research_memory=value),
        source=dict(original='W1.json'),facts=facts)
    next_mem=research_memory.retain(dict(candidate_memory=prior_mem),job,
        dict(research_memory=dict(question='Next step',clues=[])),
        source=dict(original='W2.json'),facts=dict(candidates={},references={}))
    assert len(next_mem['retained_negatives'])==1
    def no_reload(*args,**kwargs):raise AssertionError('Reuse accepted retained_negative reference facts')
    monkeypatch.setattr(accepted_prefix,'member',no_reload)
    reused=accepted_prefix._research_memory_facts(root,job['history']['prefix'],job,
        dict(research_memory=value),dict(materials=[]),None,prior=dict(candidate_memory=next_mem))
    assert reused['references'][original]==original
