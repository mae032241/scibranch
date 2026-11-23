"""Cold package capabilities are retired; ordinary owners and paused controls remain."""
import sys
from copy import deepcopy

import pytest

from scidiscovery.research_loop import (budget, checkpoint, cli, contracts as c, controller, execution_facts,
    instance_archive as archive, instance_owner as owner)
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


def _fragment_brief(*, names=(), calls=(), science=None):
    value=dict(binding=dict(attempt=0),science=dict(status='present'),
        materials=[dict(name=name,original=dict(retention='archived')) for name in names],
        omitted_materials=2,material_status='observed',missing_native_originals=['usage.json'])
    execution_view=dict(version=1,calls=list(calls),omitted_rows=0,
        unresolved_calls=sum(row['status'] in execution_facts.PENDING_EXECUTION_STATES|{'unknown'} for row in calls),
        counts_are='exact_within_accepted_scope',observed_calls=len(calls),additional_calls=0)
    packet=checkpoint._make_brief(dict(step=2,role='W'),value,science=science,
        execution_view=execution_view)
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
    assert [row['name'] for row in packet['direct_files']]==authored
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
    assert packet['scientific_summary'] is None and packet['omitted_summary']==1
    assert packet['current_understanding'] is None and packet['omitted_understanding']==1
    assert packet['limitations']==[] and packet['omitted_limitations']==1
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
