"""Current-operation refusals retain verified original execution facts."""
import json
from pathlib import Path

import pytest

from execution_fixtures import execution_registry
from test_local_managed import local
from scidiscovery.research_loop import budget, contracts as c, experiments as e
from scidiscovery.research_loop.local_experiments import LocalExecution


@pytest.mark.process_e2e
@pytest.mark.parametrize('command',['query','collect','cancel'])
@pytest.mark.parametrize('damage',[False,True],ids=['verified-terminal','damaged-original'])
def test_refused_operation_keeps_verified_terminal_without_provider_calls(local,monkeypatch,capsys,command,damage):
    root,script,config,path=local
    assert e.main(['--config',str(path),'run','--script',str(script),'--experiment-dir',str(root)])==0
    completed=json.loads(capsys.readouterr().out)
    call=completed['call_id'];directory=e.Records(config).directory(call)
    originals={name:(directory/name).read_bytes() for name in (
        'accepted.json','submission.json','terminal.json','completed.json','execution-observation.json')}
    if damage:
        observation=directory/'execution-observation.json'
        observation.chmod(0o600);observation.write_bytes(b'{')
    def forbidden(*args,**kwargs):pytest.fail('A refused operation must only read retained originals')
    for name in ('prepare','submit','lookup_submission','status_details','result','collect_original','cancel_original'):
        monkeypatch.setattr(LocalExecution,name,forbidden)
    if command!='cancel':
        # An explicit core original-interface preflight denial. Local cancel is
        # naturally absent from its frozen lifecycle contract.
        def unavailable(*args,**kwargs):raise e.UnsupportedExecution('Original interface capability unavailable')
        monkeypatch.setattr(e,'original_adapter',unavailable)
    assert e.main(['--config',str(path),command,'--call-id',call])==(3 if damage else 2)
    result=json.loads(capsys.readouterr().out)
    assert result['accepted'] is True and result['call_id']==call
    if damage:
        assert result['status']=='integrity_error' and 'state' not in result
        assert result['handoff']['action']=='reconcile_or_stop'
        assert 'integrity' in result['note']
    else:
        assert result['status']=='unavailable' and result['state']=='known_success'
        assert result['handoff']['action']=='consume_terminal'
        assert result['handoff']['call_id']==call
    assert len(e.Records(config).calls())==1
    for name,data in originals.items():
        if name!='execution-observation.json' or not damage:assert (directory/name).read_bytes()==data


def test_cancel_capability_refusal_without_terminal_does_not_claim_original_unknown(local,monkeypatch,capsys):
    _,script,config,path=local
    monkeypatch.setattr(LocalExecution,'submit',lambda self,payload:(payload.name,'running'))
    assert e.main(['--config',str(path),'run','--script',str(script)])==2
    call=json.loads(capsys.readouterr().out)['call_id']
    def forbidden(*args,**kwargs):pytest.fail('Capability refusal cannot query, collect or submit')
    for name in ('submit','status_details','result','collect_original','cancel_original'):
        monkeypatch.setattr(LocalExecution,name,forbidden)
    assert e.main(['--config',str(path),'cancel','--call-id',call])==2
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='unavailable' and result['accepted'] is True and result['call_id']==call
    assert 'state' not in result and result['handoff']['reason']=='original_operation_unavailable'
    assert len(e.Records(config).calls())==1


@pytest.mark.process_e2e
@pytest.mark.parametrize('command',['query','collect'])
@pytest.mark.parametrize('observation',['verified','absent','damaged'])
@pytest.mark.parametrize('error_type,seam',[(OSError,'load'),(ValueError,'original_adapter')])
def test_local_preflight_failure_preserves_accepted_original(local,monkeypatch,capsys,command,observation,error_type,seam):
    root,script,config,path=local
    if observation=='absent':
        monkeypatch.setattr(LocalExecution,'submit',lambda self,payload:(payload.name,'running'))
    assert e.main(['--config',str(path),'run','--script',str(script),'--experiment-dir',str(root)])==(2 if observation=='absent' else 0)
    initial=json.loads(capsys.readouterr().out)
    call=initial['call_id'];records=e.Records(config);directory=records.directory(call)
    accepted=records.accepted(call)
    names=['accepted.json','submission.json']
    if observation!='absent':
        names.extend(('process.json','terminal.json','completed.json','execution-observation.json',
            'stdout.raw','stderr.raw','outputs/value.txt','outputs/result.json'))
    originals={name:(directory/name).read_bytes() for name in names}
    prepared=Path(accepted['prepared']['local_path']);prepared_bytes=prepared.read_bytes()
    if observation=='damaged':
        observed=directory/'execution-observation.json'
        observed.chmod(0o600);observed.write_bytes(b'{')
    def forbidden(*args,**kwargs):pytest.fail('Local preflight failure must not enter a provider operation')
    for name in ('prepare','submit','lookup_submission','status_details','result','collect_original','cancel_original'):
        monkeypatch.setattr(LocalExecution,name,forbidden)
    secret='private host /opt/hidden-preflight/control.json token=synthetic-secret'
    def failed(*args,**kwargs):raise error_type(secret)
    monkeypatch.setattr(e,seam,failed)
    diagnostic_root=records.root.parent/'execution-diagnostics';diagnostics=[]
    write=c.write
    def retain_diagnostic(target,value,*args,**kwargs):
        if Path(target).parent==diagnostic_root:diagnostics.append(Path(target))
        return write(target,value,*args,**kwargs)
    monkeypatch.setattr(c,'write',retain_diagnostic)
    assert e.main(['--config',str(path),command,'--call-id',call])==(3 if observation=='damaged' or error_type is OSError else 2)
    result=json.loads(capsys.readouterr().out)
    assert result['accepted'] is True and result['call_id']==call
    assert secret not in json.dumps(result) and 'hidden-preflight' not in json.dumps(result)
    assert any(secret in target.read_text() for target in diagnostics)
    if observation=='damaged':
        assert result['status']=='integrity_error' and 'state' not in result
        assert result['handoff']['action']=='reconcile_or_stop'
    else:
        assert result['status']=='unavailable'
        assert 'provider_error' not in result['note'] and 'caller_error' not in result
        if observation=='verified':
            assert result['state']=='known_success' and result['handoff']['action']=='consume_terminal'
        else:
            assert 'state' not in result and result['handoff']['reason']=='original_operation_unavailable'
            assert 'preflight' in result['handoff']['instruction']
            assert not (directory/'execution-observation.json').exists()
    assert result['handoff']['call_id']==call and records.calls()==[directory]
    assert records.accepted(call)==accepted and prepared.read_bytes()==prepared_bytes
    assert all((directory/name).read_bytes()==data for name,data in originals.items()
        if name!='execution-observation.json' or observation!='damaged')


@pytest.mark.process_e2e
@pytest.mark.parametrize('terminal',['known_success','known_failed'])
@pytest.mark.parametrize('error_type',[RuntimeError,OSError,ValueError,TimeoutError])
def test_provider_operation_failure_retains_existing_terminal_state(local,monkeypatch,capsys,terminal,error_type):
    root,script,config,path=local
    if terminal=='known_failed':
        with script.open('a') as stream:stream.write('sys.exit(7)\n')
    assert e.main(['--config',str(path),'run','--script',str(script),'--experiment-dir',str(root)])==(0 if terminal=='known_success' else 1)
    completed=json.loads(capsys.readouterr().out)
    assert completed['status']==terminal
    call=completed['call_id'];records=e.Records(config);directory=records.directory(call)
    originals={name:(directory/name).read_bytes() for name in (
        'accepted.json','submission.json','process.json','terminal.json','completed.json',
        'execution-observation.json','stdout.raw','stderr.raw','outputs/value.txt','outputs/result.json')}
    def forbidden(*args,**kwargs):pytest.fail('Failure feedback cannot query, collect, rebuild or submit')
    for command in ('query','collect'):
        # Each operation must enter its own failing seam against the same unchanged
        # originals; neither a previous patch nor a cached response may satisfy it.
        called=[]
        def failed(*args,**kwargs):
            called.append(command)
            raise error_type('synthetic private SSH destination hidden-node.internal')
        with monkeypatch.context() as operation:
            for name in ('prepare','submit','lookup_submission','status_details','result','collect_original','cancel_original'):
                operation.setattr(LocalExecution,name,forbidden)
            operation.setattr(LocalExecution,'status_details' if command=='query' else 'collect_original',failed)
            assert e.main(['--config',str(path),command,'--call-id',call])==(2 if error_type is ValueError else 3)
        result=json.loads(capsys.readouterr().out)
        assert result['status']=='unknown' and result['accepted'] is True
        assert result['call_id']==call and result['state']==terminal
        assert result['handoff']['action']=='consume_terminal' and result['handoff']['call_id']==call
        assert 'hidden-node.internal' not in json.dumps(result)
        assert called==[command] and records.calls()==[directory]
        assert all((directory/name).read_bytes()==data for name,data in originals.items())


def test_accepted_input_integrity_error_never_becomes_caller_repair(local,monkeypatch,capsys):
    _,script,config,path=local
    def damaged(*args,**kwargs):raise e.IntegrityError('private original path /opt/hidden-call/control.json')
    def forbidden(*args,**kwargs):pytest.fail('Damaged accepted inputs cannot reach submit')
    monkeypatch.setattr(e,'verify_scientific_inputs',damaged)
    monkeypatch.setattr(LocalExecution,'submit',forbidden)
    assert e.main(['--config',str(path),'run','--script',str(script)])==3
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='integrity_error' and result['accepted'] is True
    assert result['handoff']['action']=='reconcile_or_stop'
    assert '/opt/hidden-call' not in json.dumps(result)
    assert e.Records(config).accepted(result['call_id'])['call_id']==result['call_id']


@pytest.fixture
def research_review(tmp_path,monkeypatch):
    stamp=dict(boot_id='original-boot',at_boottime=100.,at_unix=1000.)
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(stamp))
    scope=dict(step=1);anchor=dict(sha256='original-task',bytes=1)
    attempt=dict(number=0,execution_key=anchor)
    config=dict(scope=scope,native_attempt=attempt,
        admission=dict(version=e.ADMISSION_VERSION,mode='soft',directory=str(tmp_path),stage_anchor=anchor))
    value=dict(scope=scope,stage_anchor=anchor,native_attempt=attempt,boot_id=stamp['boot_id'],
        deadline_boottime=150.,valid_until_boottime=110.,pending=False,reason=None,
        research_wall_deadline=dict(boot_id=stamp['boot_id'],at_boottime=200.))
    def feedback():
        (tmp_path/'review.json').write_text(json.dumps(value))
        return e.review_feedback(config)
    return value,feedback


@pytest.mark.parametrize('observation',['live','expired','advisory_deadline_reached','legacy'])
def test_review_feedback_keeps_original_cutoff_distinct_from_observation_lease(research_review,observation):
    value,feedback=research_review
    cutoff=dict(value['research_wall_deadline'])
    if observation=='expired':value['valid_until_boottime']=99.
    elif observation=='advisory_deadline_reached':value['deadline_boottime']=99.
    elif observation=='legacy':del value['research_wall_deadline']
    result=feedback()
    if observation=='legacy':assert 'research_wall_deadline' not in result
    else:assert result['research_wall_deadline']==cutoff
    if observation=='expired':assert result['reason']=='host_review_observation_expired'
    elif observation=='advisory_deadline_reached':assert result['reason']=='review_deadline_reached'


@pytest.mark.parametrize('damage',['scope','stage_anchor','native_attempt','boot_id'])
def test_review_feedback_withholds_cutoff_without_original_binding(research_review,damage):
    value,feedback=research_review
    value[damage]='changed-original'
    result=feedback()
    assert 'research_wall_deadline' not in result
    assert result['reason']=='current_review_observation_unavailable' and result['enforced'] is False


@pytest.mark.parametrize('damage,reason,enforced',[
    (damage,'target_tokens_reached',False) for damage in (
        'cutoff_boot','cutoff_extra','cutoff_missing','cutoff_zero',
        'cutoff_bool','cutoff_infinite','cutoff_nan')
] + [
    # Optional cutoff validation is independent of the retained stop reason.
    ('cutoff_extra','reserve_reached',True),
])
def test_invalid_optional_cutoff_preserves_validated_review_status(research_review,damage,reason,enforced):
    value,feedback=research_review
    value.update(pending=True,reason=reason)
    if damage=='cutoff_boot':value['research_wall_deadline']['boot_id']='other-boot'
    elif damage=='cutoff_extra':value['research_wall_deadline']['private_path']='/private/host-control'
    elif damage=='cutoff_missing':del value['research_wall_deadline']['at_boottime']
    else:
        value['research_wall_deadline']['at_boottime']={
            'cutoff_zero':0.,'cutoff_bool':True,'cutoff_infinite':float('inf'),'cutoff_nan':float('nan')}[damage]
    result=feedback()
    assert 'research_wall_deadline' not in result
    assert result['requested'] is True and result['reason']==reason and result['enforced'] is enforced
    assert 'private' not in json.dumps(result)
