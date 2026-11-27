"""Cold package capabilities are retired; ordinary owners and paused controls remain."""
import sys
import json
from copy import deepcopy

import pytest

from scidiscovery.research_loop import (budget, checkpoint, cli, contracts as c, controller, execution_facts,
    instance_archive as archive, instance_owner as owner, native, continuation)
from test_direct_input_bindings import stopped_seals
from test_history_handoff import finish


@pytest.fixture
def cold(tmp_path, monkeypatch, request):
    public=tmp_path/'public';public.mkdir();objective=public/'objective.md';objective.write_text('Preserve a complete sealed scientific instance.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,[sys.executable],max_tokens=2000,max_seconds=60,max_steps=4,
        model='fixture',reasoning_effort='high',search_policy=None,experiment_mode='external',node_budget_mode='soft',
        storage_policy=getattr(request, 'param', None))
    stopped_seals(monkeypatch)
    finish(root,1,'H',[],action='experiment',files={'result.txt':'Exact sealed scientific bytes.\n'})
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'paused','Cold fixture explicit inactive boundary')
    anchor=tmp_path/'anchor';anchor.mkdir()
    return root,anchor


@pytest.mark.parametrize('name', ['checkpoint_enroll', 'checkpoint_export', 'checkpoint_restore'])
def test_cold_checkpoint_public_apis_are_unavailable(name):
    assert not hasattr(archive, name)


@pytest.mark.parametrize('command', ['checkpoint-enroll', 'checkpoint-export', 'checkpoint-restore'])
def test_cold_checkpoint_commands_reject_before_creating_state(tmp_path, command):
    root = tmp_path / 'absent-instance'
    anchor = tmp_path / 'new-anchor'
    package = tmp_path / 'historical-package'
    package.mkdir()
    original = package / 'checkpoint.json'
    raw = b'Existing cold package bytes stay untouched.\n'
    original.write_bytes(raw)
    output = tmp_path / 'new-checkpoint'
    options = {
        'checkpoint-enroll': ['--root', str(root), '--anchor-directory', str(anchor)],
        'checkpoint-export': ['--root', str(root), '--output', str(output)],
        'checkpoint-restore': ['--root', str(root), '--package', str(package)],
    }
    with pytest.raises(SystemExit) as error:
        cli.main([command, *options[command]])
    assert error.value.code == 2
    assert not root.exists() and not anchor.exists() and not output.exists()
    assert original.read_bytes() == raw
    assert [path.name for path in package.iterdir()] == ['checkpoint.json']


def test_ordinary_owner_and_paused_controls_preserve_existing_budget(cold):
    root, anchor = cold
    ledger = root / 'control-ledger'
    saved = {path.name: path.read_bytes() for path in ledger.iterdir()}
    consumed = budget.snapshot(root)['consumed_seconds']
    assert owner.require_owner(root) is None
    with owner.lease(root):
        with controller._writer(root):
            pass
    assert budget.snapshot(root)['consumed_seconds'] == consumed
    assert {path.name: path.read_bytes() for path in ledger.iterdir()} == saved
    assert not (root / owner.BINDING).exists()
    assert 'cold_owner' not in c.read(root / 'settings-identity.json')
    assert list(anchor.iterdir()) == []


def _fragment_brief(*, names=(), calls=(), science=None, notes=None, history=None, details=None):
    value=dict(binding=dict(attempt=0),science=dict(status='present'),
        materials=[dict(name=name,original=dict(retention='archived')) for name in names],
        omitted_materials=2,material_status='observed',missing_native_originals=['usage.json'])
    execution_view=dict(version=1,calls=list(calls),omitted_rows=0,
        unresolved_calls=sum(row['status'] in execution_facts.PENDING_EXECUTION_STATES|{'unknown'} for row in calls),
        counts_are='exact_within_accepted_scope',observed_calls=len(calls),additional_calls=0)
    packet=checkpoint._make_brief(dict(step=2,role='W',history=history or {}),value,science=science,
        execution_view=execution_view,research_note_view=notes,details=details)
    return packet,value


def test_new_fragment_brief_prioritizes_exact_artifacts_and_counts_routine_files():
    routine=[f'experiments/call-1/artifacts/{name}' for name in
        ('result.json','execution-logs/stdout.txt','execution-logs/stderr.txt')]
    authored=['work/artifacts/完整分析.csv','experiments/call-1/artifacts/fit.csv',
        'work/artifacts/result.json']
    calls=[dict(call_id=f'call-{index}',status='known_success',
        scientific_result='Accepted terminal result. '*100) for index in range(12)]
    packet,value=_fragment_brief(names=routine+authored,calls=calls,
        science=dict(summary='Authored summary.',scientific_result='Authored understanding.',
            limitations=['Limited to the measured temperature.'],stage_intent='continue'))
    assert len(checkpoint._bytes(packet))<=checkpoint.NEW_BRIEF_BYTES
    assert sorted(row['name'] for row in packet['direct_files'])==sorted(authored)
    assert all(row['name_truncated'] is False for row in packet['direct_files'])
    assert packet['omitted_files']==5 and packet['truncated'] is True
    assert packet['execution_facts']['omitted_rows']>0
    assert packet['missing_native_originals']==['usage.json']
    assert packet['material_status']=='observed' and 'Unsealed' in packet['scope']
    assert [row['name'] for row in value['materials']]==routine+authored
    assert packet['limitations']==['Limited to the measured temperature.']


@pytest.mark.parametrize('status',['unknown',*sorted(execution_facts.PENDING_EXECUTION_STATES)])
def test_new_fragment_brief_preserves_unresolved_identity_cause_and_reconciliation(status):
    unknown=dict(call_id='original-call',status=status,observation_basis='accepted_call',
        native_state=status,scientific_result='unavailable',
        public_error=dict(code='submission_unknown',diagnostic='Same-call uncertainty. '*400),
        navigation=dict(reconcile='experiments/original-call/reconcile.json',result=['optional-result.json']))
    packet,_=_fragment_brief(calls=[unknown,
        dict(call_id='finished-call',status='known_success',scientific_result='Optional result. '*100)])
    assert checkpoint.NEW_BRIEF_BYTES<len(checkpoint._bytes(packet))<=checkpoint.MAX_BRIEF_BYTES
    facts=packet['execution_facts']
    assert facts['calls'][0]['call_id']==unknown['call_id']
    assert facts['calls'][0]['public_error']==unknown['public_error']
    assert facts['calls'][0]['navigation']['reconcile']==unknown['navigation']['reconcile']
    assert facts['unresolved_shown']==1 and facts['unresolved_omitted']==0
    assert facts['unresolved_id_access']=='complete'


def test_new_fragment_brief_omits_claims_with_their_whole_limitations():
    limitation='A complete authored limitation. '*700
    packet,_=_fragment_brief(science=dict(summary='Summary tied to its limitation.',
        scientific_result='Understanding tied to its limitation.',limitations=[limitation],
        stage_intent='continue'))
    assert len(checkpoint._bytes(packet))<=checkpoint.NEW_BRIEF_BYTES
    assert 'scientific_summary' not in packet and packet['omitted_summary']==1
    assert 'current_understanding' not in packet and packet['omitted_understanding']==1
    assert 'limitations' not in packet and packet['omitted_limitations']==1
    assert packet['truncated'] is True


def test_saved_fragment_brief_keeps_legacy_acceptance_bound_and_original_bytes():
    saved=dict(version=1,task='science-task.json',authored='原始' * 1800,
        direct_files=[dict(name='work/artifacts/exact.csv',name_truncated=False)],
        execution_facts=dict(calls=[dict(call_id='old-unknown',status='unknown',
            navigation=dict(reconcile='same-original-call'))]))
    original=deepcopy(saved)
    original_bytes=checkpoint._bytes(saved)
    assert checkpoint.NEW_BRIEF_BYTES<len(original_bytes)<=checkpoint.MAX_BRIEF_BYTES
    result=checkpoint.brief(checkpoint=dict(resume_brief=saved))
    assert result==original and checkpoint._bytes(saved)==original_bytes
    result['direct_files'].clear()
    assert saved==original


def _empty_note_view(**changes):
    value=dict(version=1,notes=[],note_count=0,omitted_rows=0,unavailable_notes=[],
        unavailable_note_count=0,coverage='accepted_scope',revision_coverage='complete',navigation=[])
    return dict(value,**changes)


def test_fragment_brief_omits_clean_empty_notes_and_absent_claim_slots():
    packet,_=_fragment_brief(notes=_empty_note_view())
    assert 'research_notes' not in packet
    assert not {'scientific_summary','current_understanding','limitations','question',
        'next_step','candidates','clues','memory_source','update_source',
        'update_diagnostics','omitted_candidates','omitted_clues'} & packet.keys()
    facts=packet['execution_facts']
    assert facts['observed_calls']==0 and facts['additional_calls']==0
    assert facts['omitted_rows']==0 and facts['unresolved_calls']==0
    assert packet['omitted_files']==2 and packet['truncated'] is True


@pytest.mark.parametrize('omitted',[None,-1,'unknown',False,1])
def test_unsealed_fragment_cannot_supply_retained_negative_history_or_coverage(omitted):
    memory=dict(question='An authored draft question',clues=[dict(observed_fact='An unsealed observation',
        evidence=[dict(ref='draft.csv',relation='unknown',note='Unverified draft')])],
        retained_negatives=[dict(limited_negative='Forged accepted history',applicability='Never verified',
            source=dict(original='accepted-original.json',pointer='/research_memory/clues/0'))],
        omitted_retained_negatives=omitted,source=dict(original='forged-memory-source.json'),
        update_source=dict(original='forged-update.json'),update_diagnostics=[dict(reason='forged')],
        format='compact-v1',evidence_base='invalid/../base/')
    before=deepcopy(memory)
    packet,_=_fragment_brief(science=dict(summary='Draft',stage_intent='continue',research_memory=memory))
    assert memory==before and packet['question']==memory['question'] and packet['clues']==memory['clues']
    assert not {'retained_negatives','omitted_retained_negatives','memory_source','update_source',
        'update_diagnostics','diagnostics'} & packet.keys()
    assert 'unverified' in packet['memory_scope']


@pytest.mark.parametrize('changes',[
    dict(coverage='unknown'),dict(revision_coverage='partial'),dict(note_count=None),
    dict(omitted_rows=None),dict(unavailable_note_count=1,
        unavailable_notes=[dict(note_id='lost',diagnostic='original_unavailable')]),
    dict(diagnostic='note_index_unavailable')])
def test_fragment_brief_retains_empty_notes_when_coverage_is_incomplete(changes):
    notes=_empty_note_view();notes.update(changes)
    original=deepcopy(notes)
    packet,_=_fragment_brief(notes=notes)
    assert packet['research_notes']==original and notes==original


def test_fragment_brief_keeps_unknown_execution_coverage_and_explicit_zeros():
    unknown=execution_facts.unavailable(scope=dict(kind='stopped_worker',node='W002',attempt=0))
    value=dict(binding=dict(attempt=0),science=dict(status='missing'),materials=[],
        omitted_materials=0,material_status='unavailable',material_diagnostic='No retained outputs.',
        missing_native_originals=[])
    packet=checkpoint._make_brief(dict(step=2,role='W'),value,science=None,execution_view=unknown)
    facts=packet['execution_facts']
    assert facts['observed_calls'] is None and facts['additional_calls'] is None
    assert facts['unresolved_omitted'] is None and facts['unresolved_id_access']=='unavailable'
    assert facts['scope']['attempt']==0 and packet['omitted_files']==0
    assert packet['material_diagnostic']=='retained_materials_unavailable'


def test_fragment_brief_uses_producer_catalog_instead_of_legacy_unfinished_index():
    plan=dict(remaining_count=1,index='inputs/history/nodes/original/002/index.json',
        remaining=[],omitted_count=1)
    history=dict(view=dict(mechanisms=dict(unfinished_plan=plan)))
    legacy,_=_fragment_brief(history=history)
    assert 'unfinished_mechanisms' not in legacy
    history['view']['mechanisms'].update(index='inputs/history/breadth-table.json',
        catalog=dict(path='inputs/history/breadth-table.json'))
    current,_=_fragment_brief(history=history)
    assert current['unfinished_mechanisms']['index']=='inputs/history/breadth-table.json'
    assert current['unfinished_mechanisms']['count']==1


def test_fragment_brief_preserves_reconciliation_and_coverage_at_hard_bound():
    calls=[dict(call_id=f'pending-{index:03d}',node='W002',status='unknown',
        observation_basis='accepted_call',scientific_result='not_accepted',native_state='unknown',
        public_error=dict(code='submission_unknown',diagnostic='Preserve this exact original. '*12),
        navigation=dict(reconcile=[f'work/experiments/pending-{index:03d}/reconcile.json']))
        for index in range(80)]
    original=deepcopy(calls);details={}
    packet,_=_fragment_brief(calls=calls,details=details)
    assert details=={}
    assert len(checkpoint._bytes(packet))<=checkpoint.MAX_BRIEF_BYTES
    facts=packet['execution_facts']
    assert 0<facts['unresolved_shown']<80
    assert facts['unresolved_omitted']==80-facts['unresolved_shown']
    assert facts['unresolved_id_access']=='limited' and facts['omitted_rows']>0
    assert facts['observed_calls']==80 and facts['additional_calls']==0
    for row in facts['calls']:
        index=int(row['call_id'].split('-')[1])
        assert row['node']=='W002' and row['navigation']==calls[index]['navigation']
        assert row['public_error']==calls[index]['public_error']
    assert calls==original


def test_fragment_brief_reserves_a_material_entry_before_a_large_whole_claim():
    summary='A whole authored summary. '*250
    packet,_=_fragment_brief(names=['work/artifacts/qualified.csv'],
        science=dict(summary=summary,scientific_result='Understanding.',
            limitations=['Its full applicable limitation. '*35],stage_intent='continue'))
    assert packet['direct_files'][0]['path']=='work/artifacts/qualified.csv'
    assert len(checkpoint._bytes(packet))<=checkpoint.NEW_BRIEF_BYTES


def _overflow_brief():
    clues=[dict(observed_fact=f'Unique observation {index}: '+('Measured whole observation. '*15),
        applicability='Only the declared synthetic regime.',
        evidence=[dict(ref=f'work/artifacts/observation-{index}.csv',relation='supports',
            note='Retain this original as an authored claim.')]) for index in range(10)]
    details={}
    packet,value=_fragment_brief(names=['work/artifacts/observation-0.csv'],details=details,
        science=dict(summary='A complete conditional summary.',scientific_result='Understanding.',
            limitations=['Limited to this declared regime.'],stage_intent='continue',
            research_memory=dict(question='Which observation discriminates?',clues=clues)))
    return packet,details,clues


def test_overflow_page_retains_displaced_whole_claims_and_exact_public_binding():
    packet,details,clues=_overflow_brief()
    assert len(checkpoint._bytes(packet))<=checkpoint.COMPACT_BRIEF_BYTES
    displaced=[row['value'] for row in details['claims'] if row['kind']=='clue']
    assert packet['clues']+displaced==clues
    assert packet['omitted_clues']==len(displaced)>0
    assert details['source']==packet['source']
    saved=dict(resume_brief=packet,resume_details=details)
    envelope=checkpoint.resume(checkpoint=saved)
    assert envelope['version']==2 and continuation.new_context_brief(saved)==envelope
    assert checkpoint.resume_parts(envelope)==(packet,details)
    assert checkpoint.brief(checkpoint=saved)==packet


def test_overflow_publisher_writes_only_validated_details_and_public_brief(tmp_path):
    packet,details,_=_overflow_brief()
    envelope=checkpoint.resume(checkpoint=dict(resume_brief=packet,resume_details=details))
    native.write_science_resume(tmp_path,intent=dict(science_resume=envelope))
    page=tmp_path/packet['details']['path']
    assert page.read_bytes()==checkpoint._bytes(details)
    assert json.loads((tmp_path/'work/science-resume.json').read_text())==packet
    assert page.stat().st_mode & 0o777 == 0o400
    # A retry republishes the same accepted bytes and public name.
    native.write_science_resume(tmp_path,intent=dict(science_resume=envelope))
    assert page.read_bytes()==checkpoint._bytes(details)
    assert sorted(path.name for path in (tmp_path/'work').iterdir())==[
        page.name,'science-resume.json']


@pytest.mark.parametrize('field',['path','size_bytes','sha256','body','source'])
def test_overflow_envelope_refuses_changed_details_before_publication(tmp_path,field):
    packet,details,_=_overflow_brief()
    envelope=checkpoint.resume(checkpoint=dict(resume_brief=packet,resume_details=details))
    changed=deepcopy(envelope)
    if field=='body':changed['details']['claims'][0]['value']['observed_fact']='Changed original claim.'
    elif field=='source':changed['details']['source']['attempt']=1
    else:changed['brief']['details'][field]=('../private.json' if field=='path' else
        0 if field=='size_bytes' else '0'*64)
    with pytest.raises(ValueError):checkpoint.resume_parts(changed)
    with pytest.raises(ValueError,match='differs'):
        continuation._validate_new_context_brief(dict(context_mode='new_context',science_resume=changed),
            dict(resume_brief=packet,resume_details=details))
    native.write_science_resume(tmp_path,intent=dict(science_resume=changed))
    assert [path.name for path in (tmp_path/'work').iterdir()]==['science-resume.json']
    assert json.loads((tmp_path/'work/science-resume.json').read_text())['diagnostic']=='science_resume_view_unavailable'


def test_short_legacy_resume_does_not_create_an_overflow_page(tmp_path):
    packet,_=_fragment_brief(science=dict(summary='Short.',scientific_result='Known within limits.',
        limitations=['Limited regime.'],stage_intent='continue'),details={})
    frozen=deepcopy(packet)
    envelope=checkpoint.resume(checkpoint=dict(resume_brief=packet))
    assert envelope==frozen and envelope['version']==1
    native.write_science_resume(tmp_path,intent=dict(science_resume=envelope))
    assert [path.name for path in (tmp_path/'work').iterdir()]==['science-resume.json']
    assert packet==frozen


def test_overflow_render_inlines_only_compact_brief_and_retains_page_locator():
    packet,details,_=_overflow_brief()
    envelope=checkpoint.resume(checkpoint=dict(resume_brief=packet,resume_details=details))
    job=dict(role='W',step=2)
    prompt,_,_=native.render_scientific_request(job,dict(c.response_instructions(job)),
        dict(continuation_kind='fragment',context_mode='new_context',science_resume=envelope),
        backend_name='codex',instruction_transport='prompt')
    shown,_=json.JSONDecoder().raw_decode(prompt.split('\nFrozen resume brief: ',1)[1])
    assert shown==packet and shown['details']['path'] in prompt
    assert details['scope'] not in prompt
    for row in details['claims']:
        if row['kind']=='clue':assert row['value']['observed_fact'] not in prompt


def test_overflow_publication_replaces_symlinks_without_touching_their_targets(tmp_path):
    packet,details,_=_overflow_brief()
    outside=tmp_path/'unrelated.txt';outside.write_text('Preserve these unrelated bytes.')
    work=tmp_path/'work';work.mkdir()
    page=tmp_path/packet['details']['path'];page.symlink_to(outside)
    (work/'science-resume.json').symlink_to(outside)
    envelope=checkpoint.resume(checkpoint=dict(resume_brief=packet,resume_details=details))
    native.write_science_resume(tmp_path,intent=dict(science_resume=envelope))
    assert outside.read_text()=='Preserve these unrelated bytes.'
    assert not page.is_symlink() and not (work/'science-resume.json').is_symlink()
    assert page.read_bytes()==checkpoint._bytes(details)
    short,_=_fragment_brief()
    native.write_science_resume(tmp_path,intent=dict(science_resume=short))
    current=json.loads((work/'science-resume.json').read_text())
    assert current==short and 'details' not in current
    assert page.read_bytes()==checkpoint._bytes(details)


def test_material_failure_does_not_publish_host_exception_paths():
    secret='/private/host/retained-output/customer-token.json'
    value=dict(binding=dict(attempt=0),science=dict(status='missing'),materials=[],
        omitted_materials=0,material_status='unavailable',missing_native_originals=[],
        material_diagnostic=f'[Errno 13] Permission denied: {secret}')
    packet=checkpoint._make_brief(dict(step=2,role='W'),value,science=None,
        execution_view=execution_facts.unavailable(scope=dict(kind='stopped_worker',node='W002')))
    assert secret not in checkpoint._bytes(packet).decode()
    assert packet['material_diagnostic']=='retained_materials_unavailable'
    assert secret in value['material_diagnostic']


def test_one_oversized_claim_gets_detail_page_even_when_the_remaining_brief_is_small():
    details={};summary='A complete authored observation. '*400
    packet,_=_fragment_brief(details=details,science=dict(summary=summary,
        scientific_result='Short understanding.',limitations=['Only this regime.'],stage_intent='continue',
        research_memory=dict(question='')))
    assert packet['omitted_summary']==1 and packet['details']['size_bytes']>checkpoint.NEW_BRIEF_BYTES
    assert 'question' not in packet and 'omitted_question' not in packet
    assert details['claims']==[dict(kind='summary',value=summary)]
    assert details['limitations']==['Only this regime.']


@pytest.mark.parametrize('field,public_field',[
    ('summary','scientific_summary'),('scientific_result','current_understanding'),('question','question')])
def test_empty_claim_slots_do_not_create_overflow_pages(field,public_field):
    science=dict(summary='Short summary.',scientific_result='Bounded understanding.',
        stage_intent='continue',research_memory=dict(question='Current question.'))
    if field=='question':science['research_memory'][field]=''
    else:science[field]=''
    original=deepcopy(science);details={}
    names=[f'work/artifacts/{index:02d}-'+('x'*150)+'.csv' for index in range(20)]
    packet,_=_fragment_brief(names=names,science=science,details=details)
    assert len(checkpoint._bytes(packet))<=checkpoint.COMPACT_BRIEF_BYTES
    assert public_field not in packet
    omitted=dict(scientific_summary='omitted_summary',current_understanding='omitted_understanding',
        question='omitted_question')[public_field]
    assert omitted not in packet
    assert details=={} and 'details' not in packet
    assert packet['omitted_files']>2 and packet['truncated'] is True
    assert science==original


def test_overflow_preserves_multiplicity_of_equal_authored_clues():
    clue=dict(limited_negative='A conditional repeated observation. '*35,
        applicability='Only the named optimizer and measured initialization.',
        evidence=[dict(ref='work/artifacts/exact.csv',relation='opposes',note='Exact retained evidence.')])
    clues=[deepcopy(clue) for _ in range(12)];details={}
    packet,_=_fragment_brief(names=['work/artifacts/exact.csv'],details=details,
        science=dict(summary='Repeated authored observations.',scientific_result='Bounded conclusion.',
            limitations=['Do not generalize outside the measured initialization.'],stage_intent='continue',
            research_memory=dict(question='Which regime remains unresolved?',clues=clues)))
    displaced=[row['value'] for row in details['claims'] if row['kind']=='clue']
    assert 0<len(packet['clues'])<len(clues)
    assert len(packet['clues'])+len(displaced)==len(clues)
    assert packet['omitted_clues']==len(displaced)
    assert all(row==clue for row in packet['clues']+displaced)
