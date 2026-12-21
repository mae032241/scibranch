"""R1 local receipts and R2 bounded results through real processes; no models."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from execution_fixtures import execution_registry
from scidiscovery.research_loop import contracts as c, controller, experiments as e, history, native, experiment_client
from scidiscovery.research_loop.local_experiments import LocalExecution
from scidiscovery.research_loop.protocol import CURRENT
from scidiscovery.research_loop import worker_execution_bridge as bridge


@pytest.fixture
def local(tmp_path, execution_registry):
    root=tmp_path/'experiment';root.mkdir()
    (root/'inputs').mkdir();(root/'inputs/value.txt').write_text('42')
    script=root/'run.py'
    script.write_text('import json,pathlib,sys\n'
        'value=int(pathlib.Path("inputs/value.txt").read_text())\n'
        'pathlib.Path("artifacts/value.txt").write_text(str(value))\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({"version":1,"metrics":[{"name":"value","value":value}],'
        '"outputs":[{"path":"artifacts/value.txt","label":"observation"}]}))\n'
        'print(json.dumps(sys.argv[1:]))\n')
    config_path=tmp_path/'config.json'
    config=e.freeze(dict(admission=dict(version=1,mode='hard'),record_dir=str(tmp_path/'receipts'),
        scope=dict(handoff_protocol=CURRENT,step=2,role='W',job_ref=dict(path='/fixture/jobs/002.json'),execution_key=dict(path='/fixture/native-evidence/002/native-intent.json'),mechanism_ref=None),
        run_argv=[sys.executable],max_seconds=10),'local_execution:command',path=config_path)
    config_path.write_text(json.dumps(config))
    # Explicit trusted host fixture seam; this is not namespace-isolation evidence.
    def trusted_callback(body,accepted,command,cwd):
        assert body==accepted['interface']['config_record']
        frozen=dict(body,execution_interface=accepted['interface'])
        assert accepted['scope']==body['scope']
        assert e.Records(frozen).accepted(accepted['call_id'])==accepted
        return command,cwd,None
    token=bridge._LOCAL_LAUNCH.set(trusted_callback)
    try:yield root,script,config,config_path
    finally:bridge._LOCAL_LAUNCH.reset(token)


def test_local_process_launch_without_original_host_owner_is_rejected(tmp_path):
    token=bridge._LOCAL_LAUNCH.set(None)
    try:
        with pytest.raises(e.UnsupportedExecution,match='no bare local subprocess fallback'):
            bridge.local_process_launch({}, {}, [sys.executable], tmp_path)
    finally:bridge._LOCAL_LAUNCH.reset(token)


@pytest.mark.parametrize('value',['0','-1','1.5','nan','inf','True'])
def test_execution_timeout_cli_rejects_nonpositive_or_noninteger_values(value):
    parser,_=e._cli_parser(configuration=False)
    with pytest.raises(e.CallerError):
        parser.parse_args(['run','--script','code/run.py','--timeout-seconds',value])


def test_execution_timeout_worker_contract_preserves_frozen_interface(local):
    _,_,config,_=local
    saved=e.encoded(config)
    adapter=e.load(config)
    contracts={row.key:row for row in e._worker_capabilities(adapter)}
    view=contracts['execution_timeout'].public_summary
    assert view['max_seconds']==10 and view['option']=='--timeout-seconds'
    assert view['wait_seconds']=='early_receipt_only_not_execution_timeout'
    assert e.encoded(config)==saved
    assert 'execution_timeout' not in {row['key'] for row in config['execution_interface']['public_capabilities']}


def test_local_default_timeout_is_frozen_in_acceptance_and_worker_options(local):
    _,script,config,path=local
    worker_options={}
    config=e.freeze(dict(config,default_timeout_seconds=3),'local_execution:command',
        path=path,worker_options=worker_options)
    original=e.encoded(config)
    adapter=e.load(config)
    descriptor=e.LocalFileDescriptor(name='default-timeout',local_path=str(script),
        size_bytes=script.stat().st_size,media_type='text/x-python')
    metadata=adapter.acceptance_metadata(descriptor)
    accepted=adapter.records.accept(descriptor,metadata,config['execution_interface'])
    assert accepted['timeout_seconds']==3
    assert accepted['config_record']['default_timeout_seconds']==3
    assert adapter.acceptance_metadata(descriptor,command_options=dict(timeout_seconds=8))['timeout_seconds']==8
    view={row.key:row.public_summary for row in e._worker_capabilities(adapter)}['execution_timeout']
    assert view['default_timeout_seconds']==3 and view['default']=='configured_default_timeout_seconds'
    assert view['max_seconds']==10
    assert worker_options==dict(max_seconds=10,default_timeout_seconds=3)
    assert e.encoded(config)==original


def test_legacy_local_timeout_remains_absent_when_no_option_was_requested(local):
    _,script,config,path=local
    worker_options={}
    frozen=e.freeze(config,'local_execution:command',path=path,worker_options=worker_options)
    adapter=e.load(frozen)
    descriptor=e.LocalFileDescriptor(name='legacy-timeout',local_path=str(script),
        size_bytes=script.stat().st_size,media_type='text/x-python')
    assert 'timeout_seconds' not in adapter.acceptance_metadata(descriptor)
    assert 'default_timeout_seconds' not in frozen
    assert worker_options==dict(max_seconds=10)
    view={row.key:row.public_summary for row in e._worker_capabilities(adapter)}['execution_timeout']
    assert view['default']=='configured_max_seconds' and 'default_timeout_seconds' not in view


@pytest.mark.parametrize('value',[None,True,0,-1,1.5,'2'])
def test_local_default_timeout_requires_positive_integer(local,value):
    from scidiscovery.research_loop.local_experiments import configure
    _,_,config,_=local
    invalid=dict(config,default_timeout_seconds=value)
    with pytest.raises(ValueError,match='positive integer'):
        LocalExecution(invalid)
    with pytest.raises(ValueError,match='positive integer'):
        configure(invalid,None,binding='command')


@pytest.mark.parametrize('drift',[-.001,2.])
@pytest.mark.parametrize('wall_first',[False,True])
def test_default_timeout_acceptance_keeps_first_hard_cutoff_across_live_observation_drift(
        local,monkeypatch,drift,wall_first):
    from scidiscovery.research_loop import budget
    _,script,config,path=local
    advice=path.parent/'review';advice.mkdir();(advice/'accept.lock').touch()
    config=e.freeze(dict(config,default_timeout_seconds=8,
        admission=dict(version=1,mode='soft',directory=str(advice),stage_anchor=config['scope']['job_ref'])),
        'local_execution:command',path=path)
    stamp=budget.clock_stamp()
    first=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+4.)
    later=dict(first,at_boottime=first['at_boottime']+drift)
    wall=dict(first,at_boottime=first['at_boottime']-1. if wall_first else first['at_boottime']+1.)
    def review(cutoff):
        return dict(requested=False,reason=None,enforced=False,inflight_usage_unknown=True,
            research_wall_deadline=wall,_research_budget_observation=dict(eligible=True,deadline=cutoff))
    reviews=iter([review(first),review(later)])
    monkeypatch.setattr(e,'review_status',lambda config:next(reviews))
    adapter=e.load(config)
    descriptor=e.LocalFileDescriptor(name='sampled-timeout',local_path=str(script),
        size_bytes=script.stat().st_size,media_type='text/x-python')
    accepted=adapter.records.accept(descriptor,adapter.acceptance_metadata(descriptor),config['execution_interface'])
    assert accepted['execution_research_deadline']==(wall if wall_first else first)
    assert accepted['timeout_seconds']==8
    original=(adapter.records.directory(descriptor.name)/'accepted.json').read_bytes()
    assert adapter.records.accepted(descriptor.name)==accepted
    assert (adapter.records.directory(descriptor.name)/'accepted.json').read_bytes()==original


def test_default_timeout_recovery_keeps_accepted_cutoff_without_new_budget_observation(local,monkeypatch):
    from scidiscovery.research_loop import budget
    _,script,config,path=local
    advice=path.parent/'review';advice.mkdir();(advice/'accept.lock').touch()
    config=e.freeze(dict(config,default_timeout_seconds=8,
        admission=dict(version=1,mode='soft',directory=str(advice),stage_anchor=config['scope']['job_ref'])),
        'local_execution:command',path=path)
    adapter=e.load(config)
    descriptor=e.LocalFileDescriptor(name='recovered-timeout',local_path=str(script),
        size_bytes=script.stat().st_size,media_type='text/x-python')
    stamp=budget.clock_stamp()
    saved=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+2.)
    metadata=dict(adapter.acceptance_metadata(descriptor),execution_research_deadline=saved)
    def forbidden(config):
        pytest.fail('Original preparation recovery must preserve its accepted budget observation')
    monkeypatch.setattr(e,'review_status',forbidden)
    recovered=[]
    accepted=adapter.records.accept(descriptor,metadata,config['execution_interface'],
        recovery_admission=lambda:recovered.append(True))
    assert recovered==[True] and accepted['execution_research_deadline']==saved


def test_default_timeout_without_a_finite_observation_defers_new_soft_admission(local,monkeypatch):
    _,script,config,path=local
    advice=path.parent/'review';advice.mkdir();(advice/'accept.lock').touch()
    config=e.freeze(dict(config,default_timeout_seconds=8,
        admission=dict(version=1,mode='soft',directory=str(advice),stage_anchor=config['scope']['job_ref'])),
        'local_execution:command',path=path)
    monkeypatch.setattr(e,'review_status',lambda config:dict(requested=True,
        reason='host_review_observation_unavailable',enforced=False,inflight_usage_unknown=True))
    with pytest.raises(e._BudgetAdmissionUnavailable,match='shared_usage_unknown'):
        e.Records(config).preflight(expected_calls=[])
    assert e.Records(config).calls()==[]


def test_execution_timeout_requires_concrete_adapter_opt_in(local,monkeypatch):
    _,script,config,_=local
    class OtherInvocation(LocalExecution):
        pass
    adapter=OtherInvocation(config)
    assert not e._supports_execution_timeout(adapter)
    assert 'execution_timeout' not in {row.key for row in e._worker_capabilities(adapter)}
    monkeypatch.setattr(e,'load',lambda config:adapter)
    with pytest.raises(e.CommandOptionsError,match='does not support --timeout-seconds'):
        e.dispatch(config,script,command_options=dict(timeout_seconds=1))
    assert e.Records(config).calls()==[]


@pytest.mark.process_e2e
@pytest.mark.parametrize('host_seconds,requested_seconds,research_seconds,default_seconds,balance_seconds',[
    (10,1,None,None,None),(.2,20,None,None,None),(10,2,.2,None,None),
    (10,None,None,1,None),(.2,None,None,2,None),(10,None,.2,2,None),(10,2,None,1,None),
    (10,None,None,2,.2),(10,3,None,1,.2)],
    ids=['requested','configured','research','default','default-configured','default-research','override-default',
        'default-hard-balance','override-hard-balance'])
def test_local_execution_timeout_keeps_original_logs_and_never_resets(local,monkeypatch,capsys,
        host_seconds,requested_seconds,research_seconds,default_seconds,balance_seconds):
    from scidiscovery.research_loop import budget
    root,script,config,path=local
    if host_seconds!=config['max_seconds'] or default_seconds is not None or balance_seconds is not None:
        updated=dict(config,max_seconds=host_seconds)
        if default_seconds is not None:updated['default_timeout_seconds']=default_seconds
        if balance_seconds is not None:
            advice=path.parent/'review';advice.mkdir();(advice/'accept.lock').touch()
            updated['admission']=dict(version=1,mode='soft',directory=str(advice),stage_anchor=config['scope']['job_ref'])
        config=e.freeze(updated,'local_execution:command',path=path)
        path.write_text(json.dumps(config))
    if research_seconds is not None or balance_seconds is not None:
        stamp=budget.clock_stamp()
        seconds=research_seconds if research_seconds is not None else balance_seconds
        cutoff=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+seconds)
        review=dict(requested=False,reason=None,enforced=False,inflight_usage_unknown=False)
        if research_seconds is not None:review['research_wall_deadline']=cutoff
        else:review['_research_budget_observation']=dict(eligible=True,deadline=cutoff)
        monkeypatch.setattr(e,'review_status',lambda config:dict(review))
    script.write_text('import pathlib,subprocess,sys,time\n'
        'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"])\n'
        'ticks=pathlib.Path(f"/proc/{child.pid}/stat").read_text().rsplit(")",1)[1].split()[19]\n'
        'print("before timeout",flush=True)\nprint(child.pid,ticks,flush=True)\n'
        'print("stderr before timeout",file=sys.stderr,flush=True)\ntime.sleep(30)\n')
    options=[] if requested_seconds is None else ['--timeout-seconds',str(requested_seconds)]
    assert e.main(['--config',str(path),'run','--script',str(script),*options])==1
    result=json.loads(capsys.readouterr().out)
    call=result['call_id'];directory=e.Records(config).directory(call)
    assert result['status']=='known_failed'
    assert result['public_error']['code']=='execution_time_limit'
    assert result['public_error']['cleanup_confirmed'] is True
    effective_request=default_seconds if requested_seconds is None else requested_seconds
    assert result['timeout_seconds']==effective_request
    assert result['terminal_reason']=='execution_time_limit' and 0<result['elapsed_seconds']<5
    accepted=e.Records(config).accepted(call)
    assert accepted['timeout_seconds']==effective_request
    assert accepted['config_record']['max_seconds']==host_seconds
    if research_seconds is not None or balance_seconds is not None:assert accepted['execution_research_deadline']==cutoff
    else:assert 'execution_research_deadline' not in accepted
    terminal=json.loads((directory/'terminal.json').read_text())
    assert terminal['deadline_reached'] is True and terminal['cleanup_confirmed'] is True
    assert terminal['wall_seconds']<5
    lines=(directory/'stdout.raw').read_text().splitlines()
    assert lines[0]=='before timeout'
    pid,ticks=lines[1].split();process_stat=Path('/proc',pid,'stat')
    try:fields=process_stat.read_text().rsplit(')',1)[1].split()
    except FileNotFoundError:fields=None
    assert fields is None or fields[19]!=ticks or fields[0] in {'Z','X','x'}
    assert (directory/'stderr.raw').read_text()=='stderr before timeout\n'
    original={name:(directory/name).read_bytes() for name in
        ('accepted.json','process.json','terminal.json','completed.json','stdout.raw','stderr.raw')}
    assert json.loads(original['process.json'])['execution_deadline']['boot_id']==budget.clock_stamp()['boot_id']
    adapter=e.load(config)
    assert adapter.status(call)=='failed'
    assert adapter.result(call)['public_error']['code']=='execution_time_limit'
    worker=bridge._stdout_result(dict(code=1,result=dict(result)),None,command='run')
    assert worker['call_id']==call and worker['terminal_reason']=='execution_time_limit'
    assert worker['elapsed_seconds']==result['elapsed_seconds']
    assert len(e.Records(config).calls())==1
    assert all((directory/name).read_bytes()==raw for name,raw in original.items())


def test_stopped_deliverables_ignore_legacy_byte_quotas_and_keep_exact_sizes(tmp_path):
    root=tmp_path/'instance';work=c.workspace(root,1)
    (work/'artifacts').mkdir(parents=True)
    first=work/'artifacts/array.bin';first.write_bytes(b'array payload')
    second=work/'artifacts/report.txt';second.write_bytes(b'original report')
    inventory=c.CurrentInventory(root,dict(step=1,role='H'),c.host_record(work),0,[],{},
        policy=dict(max_output_item_bytes=1,max_output_total_bytes=1))
    rows,mutable=c._material_inventory(root,1,inventory=inventory)
    assert [(row['path'],row['size_bytes']) for row in rows]==[
        ('inputs/parents/001/artifacts/array.bin',len(b'array payload')),
        ('inputs/parents/001/artifacts/report.txt',len(b'original report'))]
    assert set(mutable)=={first,second}
    inventory.materials=rows;inventory.mutable_materials=mutable
    assert c.collect_materials(root,1,inventory=inventory)==rows
    assert all(path.stat().st_mode&0o777==0o400 for path in mutable)
    assert first.read_bytes()==b'array payload' and second.read_bytes()==b'original report'


def test_assessment_retains_full_materials():
    material=dict(path='inputs/parents/002/artifacts/array.bin',size_bytes=50)
    prior=dict(step=2,role='A')
    current=dict(step=3,role='W',decision_context=dict(
        source_original='inputs/parents/002/conclusion.json',source_action='continue_w'))
    sources={2:dict(job=prior,seal=dict(materials=[material]),seal_ref={'path':'seal-2'}),
        3:dict(job=current,seal_ref={'path':'seal-3'})}
    members={step:dict(seal_ref={'path':f'seal-{step}'},navigation=dict(path=f'{step}.json')) for step in (2,3)}
    job=dict(step=4,role='A',instruction='assess',direct_materials=[],
        direct_refs=[dict(path='inputs/parents/003/conclusion.json')])
    policy=dict(max_output_item_bytes=1,max_output_total_bytes=1)
    handoff=c._assessment_handoff(job,sources=sources,members=members,policy=policy)
    assert handoff['previous_a']['materials']==[material['path']]
    assert 'materials_unavailable_reason' not in handoff['previous_a']


@pytest.mark.process_e2e
@pytest.mark.parametrize('option,value',[
    ('--change-intent','Training-only calibration'),
    ('--parent-plan','prior-candidate'),
],ids=['change-intent','parent-plan'])
def test_local_cli_optional_parent_options_are_ignored_without_lineage(local,monkeypatch,capsys,option,value):
    root,script,config,path=local
    effects=[]
    prepare,submit=LocalExecution.prepare,LocalExecution.submit
    def prepared(self,*args,**kwargs):
        effects.append('prepare')
        return prepare(self,*args,**kwargs)
    def submitted(self,*args,**kwargs):
        effects.append('submit')
        return submit(self,*args,**kwargs)
    monkeypatch.setattr(LocalExecution,'prepare',prepared)
    monkeypatch.setattr(LocalExecution,'submit',submitted)
    command=['--config',str(path),'run','--experiment-dir',str(root),'--script',str(script)]
    assert e.main([*command,option,value])==0
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='known_success'
    assert effects==['prepare','submit'] and len(e.Records(config).calls())==1
    accepted=e.Records(config).accepted(result['call_id'])
    assert accepted['parent']==dict(status='unknown',candidate_id=None,source='none')
    assert accepted['change_intent'] is None


@pytest.mark.process_e2e
def test_r1_snapshot_argv_facts_and_original_lookup(local,monkeypatch):
    root,script,config,_=local
    (root/'inputs/empty').mkdir()
    (root/'artifacts').mkdir();prior=root/'artifacts/prior.txt';prior.write_text('prior original')
    original=LocalExecution._execute
    def changed(self,*args):
        (root/'inputs/value.txt').write_text('99')
        original(self,*args)
    monkeypatch.setattr(LocalExecution,'_execute',changed)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=['literal $(never-run)','two words']))
    assert result['status']=='known_success' and result['returncode']==0 and result['wall_seconds']>=0
    call=result['call_id'];directory=e.Records(config).directory(call)
    accepted=json.loads((directory/'accepted.json').read_text())
    assert 'code_version' not in accepted
    assert {'run.py','inputs/value.txt'} <= {item['name'] for item in accepted['snapshot_files']}
    assert not any(item['name'].startswith('artifacts/') for item in accepted['snapshot_files'])
    assert accepted['command'][-2:]==['literal $(never-run)','two words']
    assert accepted['cwd']==str(directory/'inputs')
    assert json.loads((directory/'stdout.raw').read_text())==accepted['command'][-2:]
    assert (directory/'outputs/value.txt').read_text()=='42'
    assert prior.read_text()=='prior original' and not (root/'artifacts/value.txt').exists()
    adapter=e.load(config)
    assert adapter.lookup_submission(e.LocalFileDescriptor.model_validate(accepted['prepared']))==(call,'succeeded')
    assert adapter.collect_original(call)
    assert len(e.Records(config).calls())==1
    assert e.progress(config)['calls'][0]['result']['status']=='available'


@pytest.mark.process_e2e
@pytest.mark.parametrize('content,status',[(None,'missing'),('invalid','invalid'),
    ('{"version":1,"metrics":[{"name":"x","value":NaN}],"outputs":[]}','invalid'),
    ('{"version":1,"metrics":[],"outputs":[{"path":"../escape","label":"bad"}]}','available')])
def test_r2_bad_or_missing_result_preserves_process_success(local,content,status):
    root,script,config,_=local
    script.write_text('import pathlib\n'+('pathlib.Path("artifacts/result.json").write_text('+repr(content)+')\n'
        if content is not None else 'pathlib.Path("artifacts/empty").mkdir()\n'))
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success' and result['returncode']==0
    assert result['result']['status']==status and result['result']['metrics']==[]
    if content is not None and '../escape' in content:
        assert result['result']['outputs']==[]
        assert result['result']['diagnostics']==[dict(field='outputs[0]',code='output_original_mapping_invalid')]
    if content is not None:
        assert any(item['name']=='result.json' for item in result['outputs'])
    else:
        assert result['outputs']==[]
        assert (e.Records(config).directory(result['call_id'])/'completed.json').is_file()


@pytest.mark.process_e2e
def test_r1_input_link_rejected_before_acceptance_and_output_link_is_collection_failure(local):
    root,script,config,_=local
    (root/'inputs/link').symlink_to(root/'inputs/value.txt')
    with pytest.raises(ValueError):e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert e.Records(config).calls()==[]
    (root/'inputs/link').unlink()
    script.write_text('import pathlib\npathlib.Path("artifacts/link").symlink_to("/etc/passwd")\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success' and result['result']['status']=='unavailable'
    assert 'code_version' not in e.Records(config).accepted(result['call_id'])
    assert result['outputs']==[]


@pytest.mark.process_e2e
def test_r2_unknown_cleanup_never_upgrades_execution_or_collects(local,monkeypatch):
    from scidiscovery.research_loop import runtime
    root,script,config,_=local
    monkeypatch.setattr(runtime,'cleanup_owned_group',lambda identity:'unknown')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='unknown' and result['result']['status']=='unavailable' and result['outputs']==[]
    assert result['public_error']['code']=='execution_cleanup_unknown'
    original=e.Records(config).directory(result['call_id'])/'terminal.json'
    saved=original.read_bytes()
    script.write_text('print("independent new experiment")\n')
    followup=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert followup['status']=='unknown' and followup['call_id']!=result['call_id']
    assert original.read_bytes()==saved and len(e.Records(config).calls())==2


@pytest.mark.parametrize('launcher,mode,expected',[(['codex'],None,'local'),(['custom'],None,'external'),
    (['codex'],'external','external'),(['custom'],'local','local')])
def test_prepare_freezes_effective_mode(tmp_path,launcher,mode,expected):
    public=tmp_path/'public';public.mkdir();objective=public/'goal.md';objective.write_text('Bounded goal')
    root=tmp_path/'instance'
    settings=controller.prepare(root,objective,public,launcher,max_tokens=1000,max_seconds=30,max_steps=3,
        model='fake',reasoning_effort='high',search_policy=None,experiment_mode=mode)
    assert settings['experiment_mode']==expected
    job=c.build_job(root,1,'H',[])
    assert job['experiment_mode']==expected


@pytest.mark.process_e2e
@pytest.mark.parametrize('direction',[[],{}])
def test_r2_structured_scientific_direction_preserves_completion(local,direction):
    root,script,config,_=local
    value=dict(version=1,metrics=[dict(name='x',value=1,direction=direction)],outputs=[])
    script.write_text('import pathlib\npathlib.Path("artifacts/result.json").write_text('+repr(json.dumps(value))+')\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success' and result['result']['status']=='available'
    assert result['result']['metrics']==value['metrics']
    assert any(item['name']=='result.json' for item in result['outputs'])


@pytest.mark.process_e2e
def test_r2_cov_missing_receipt_fallback_keeps_domain_context_shape(local,monkeypatch):
    from ledger_fixture.experiments import LedgerExecution
    from ledger_fixture import lineage as cov_lineage
    root,script,config,_=local
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    directory=e.Records(config).directory(result['call_id'])
    accepted=c.read(directory/'accepted.json');accepted.pop('local_observation_version')
    monkeypatch.setattr(cov_lineage,'_receipt',lambda *args,**kwargs:None)
    adapter=LedgerExecution(dict(config,runs_root=str(root/'runs')))
    fallback=adapter.completion(directory,accepted,0,True,True)
    assert set(fallback)=={'call_id','status','candidate_id','run_id','model','parent','change_intent','scope','proofs','note',
        'result','returncode','wall_seconds'}
    assert fallback['status']=='known_success' and fallback['returncode']==0
    assert fallback['result']['status']=='unavailable'
    assert fallback['candidate_id'] is fallback['run_id'] is fallback['model'] is None


@pytest.mark.stress
def test_r2_output_metadata_capacity_preserves_known_execution(local):
    root,script,config,path=local
    nested=path.parent
    for _ in range(10):nested=nested/('deep-'+'d'*195)
    nested.mkdir(parents=True)
    body={key:value for key,value in config.items() if key!='execution_interface'}
    body['record_dir']=str(nested/'receipts')
    config=e.freeze(body,'local_execution:command',path=path)
    script.write_text('import pathlib\n'
        'for number in range(127):pathlib.Path("artifacts",str(number)+"x"*195).write_text("x")\n'
        'pathlib.Path("artifacts/result.json").write_text(\'{"version":1,"metrics":[],"outputs":[]}\')\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success' and result['returncode']==0
    assert result['result']['status']=='available'
    assert len(result['outputs'])==128
    directory=e.Records(config).directory(result['call_id'])
    assert (directory/'completed.json').stat().st_size>e.MAX_BYTES
    assert len(e.encoded(LocalExecution.public_result(result)))<20_000
    assert len(list((directory/'outputs').iterdir()))==128


@pytest.mark.process_e2e
def test_r2_excessive_json_depth_is_invalid_and_raw_result_is_retained(local):
    root,script,config,_=local
    content='['*1500+'0'+']'*1500
    script.write_text('import pathlib\npathlib.Path("artifacts/result.json").write_text('+repr(content)+')\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success' and result['result']['status']=='invalid'
    assert Path(result['outputs'][0]['path']).read_text()==content


@pytest.mark.stress
def test_full_execution_proof_and_snapshot_stream_above_old_asset_cap(local,monkeypatch):
    root,script,config,_=local
    large=root/'inputs/large.bin'
    with large.open('wb') as stream:stream.truncate(33*1024*1024)
    original_read=Path.read_bytes
    def forbid_read_bytes(path):
        if path.stat().st_size>32*1024*1024:raise AssertionError('Complete original must be copied as a stream')
        return original_read(path)
    monkeypatch.setattr(Path,'read_bytes',forbid_read_bytes)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='known_success'
    accepted=e.Records(config).accepted(result['call_id'])
    item=next(item for item in accepted['snapshot_files'] if item['name']=='inputs/large.bin')
    frozen=e.Records(config).directory(result['call_id'])/'inputs'/item['name']
    assert frozen.stat().st_size==33*1024*1024
    with frozen.open('rb') as retained,large.open('rb') as original:
        while block:=original.read(1024*1024):
            assert retained.read(len(block))==block
        assert retained.read(1)==b''


@pytest.mark.process_e2e
def test_standalone_scientific_logs_share_explicit_records_namespace(local):
    root,script,config,_=local
    script.write_text('import pathlib\nprint(pathlib.Path(__file__).parent)\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    directory=e.Records(config).directory(result['call_id'])
    observation=c.read(directory/'execution-observation.json')
    saved={path:(path.read_bytes(),path.stat().st_ino) for path in
        (directory/'outputs/execution-logs/stdout.txt',directory/'outputs/execution-logs/stderr.txt')}
    views=[]
    for _ in range(2):
        outputs=e.scientific_outputs(config,observation,include_logs=True)
        stdout=next(item for item in outputs if item.name.endswith('/stdout.txt'))
        path=Path(stdout.local_path);views.append(path)
        assert path.is_relative_to(directory/'outputs/execution-logs')
        assert str(Path(config['record_dir'])) not in path.read_text()
    assert views[0]==views[1]
    assert all((path.read_bytes(),path.stat().st_ino)==original for path,original in saved.items())
    assert views[0].stat().st_mode & 0o777==0o400


@pytest.mark.process_e2e
def test_timeout_confirmed_termination_is_failed_with_original_error(local,monkeypatch):
    import time
    root,script,config,_=local
    script.write_text('import time\nprint("started",flush=True)\ntime.sleep(30)\n')
    monkeypatch.setattr(LocalExecution,'_execution_deadline',lambda self,accepted:time.monotonic()+.2)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    directory=e.Records(config).directory(result['call_id'])
    terminal=c.read(directory/'terminal.json')
    assert terminal['cleanup_confirmed'] is True and terminal['transport_complete'] is False
    assert terminal['returncode']<0 and terminal['deadline_reached'] is True
    assert result['status']=='known_failed'
    assert result['public_error']['code']=='execution_time_limit'
    assert result['public_error']['returncode']==terminal['returncode']
    adapter=e.load(config)
    assert adapter.status_details(result['call_id'])['state']=='failed'
    assert adapter.status_details(result['call_id'])['public_error']==result['public_error']
    assert e.verify_observation(c.read(directory/'execution-observation.json'),lambda item:Path(item['path']))=='known_failed'


@pytest.mark.process_e2e
def test_legacy_unknown_failure_receipt_reconciles_same_call_without_replay(local,monkeypatch):
    import time
    root,script,config,_=local
    marker=root/'calls.txt'
    script.write_text('import pathlib,time\npathlib.Path('+repr(str(marker))+').write_text("executed once")\ntime.sleep(30)\n')
    monkeypatch.setattr(LocalExecution,'_execution_deadline',lambda self,accepted:time.monotonic()+.2)
    completion=LocalExecution.completion
    def legacy(self,*args,**kwargs):
        value=completion(self,*args,**kwargs)
        return dict(value,status='unknown')
    monkeypatch.setattr(LocalExecution,'completion',legacy)
    record=e.record_observation
    monkeypatch.setattr(e,'record_observation',lambda *args,**kwargs:None)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    call=result['call_id'];directory=e.Records(config).directory(call)
    original={name:(directory/name).read_bytes() for name in ('accepted.json','terminal.json','completed.json')}
    assert c.read(directory/'completed.json')['status']=='unknown'
    monkeypatch.setattr(e,'record_observation',record)
    monkeypatch.setattr(LocalExecution,'_execute',lambda *args:pytest.fail('Original command must never replay'))
    adapter=e.load(config)
    assert adapter.lookup_submission(e.LocalFileDescriptor.model_validate(c.read(directory/'accepted.json')['prepared']))==(call,'failed')
    observed=e.record_observation(config,adapter,call)
    assert observed['status']=='known_failed' and adapter.result(call)['status']=='known_failed'
    assert any(item.name.endswith('/stderr.txt') for item in e.scientific_outputs(config,observed,include_logs=True))
    assert e.verify_observation(observed,lambda item:Path(item['path']),verify_files=False)=='known_failed'
    assert e.record_observation(config,adapter,call)==observed
    assert all((directory/name).read_bytes()==data for name,data in original.items())
    assert marker.read_text()=='executed once' and len(e.Records(config).calls())==1


@pytest.mark.process_e2e
def test_local_outputs_separate_author_names_from_logs_and_declaration(local):
    root,script,config,_=local
    script.write_text('''from pathlib import Path
import sys
root=Path("artifacts")
(root/"Execution-Logs").mkdir()
(root/"Execution-Logs/STDERR.TXT").write_text("author")
(root/"execution-logs-2").write_text("ordinary")
(root/"RESULT.JSON").write_text("ordinary file")
for name in ("C:bad", "bad\\nname", "bad\\x85", "a/"+"b"*255):
    (root/name).parent.mkdir(exist_ok=True)
    (root/name).write_text("invalid path")
print("original",file=sys.stderr)
''')
    declaration=dict(version=1,metrics=[],outputs=[dict(path='artifacts/RESULT.JSON')])
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),
        arguments=[],result_declaration=declaration))
    assert result['status']=='known_success'
    assert result['result']['outputs']==declaration['outputs']
    assert [item['code'] for item in result['result']['diagnostics']]==['managed_output_path_invalid']*4
    directory=e.Records(config).directory(result['call_id'])
    observation=c.read(directory/'execution-observation.json')
    for _ in range(2):
        files={item.name:Path(item.local_path).read_text()
               for item in e.scientific_outputs(config,observation,include_logs=True)}
        assert files['Execution-Logs/STDERR.TXT']=='author'
        assert files['execution-logs-2']=='ordinary'
        assert files['execution-logs-3/stderr.txt']=='original\n'


def test_local_runtime_directory_alias_checked_before_snapshot(tmp_path):
    experiment = tmp_path / 'experiment'
    experiment.mkdir()
    (experiment/'Artifacts').mkdir()
    (experiment/'Artifacts/input').touch()
    if (experiment/'artifacts').exists():
        with pytest.raises(ValueError,match='exact spelling'):
            LocalExecution.files(experiment,exclude_artifacts=True)
    else:
        assert [row['name'] for row in LocalExecution.files(experiment,exclude_artifacts=True)]==['Artifacts/input']


@pytest.mark.parametrize('stage',['preparation','spawn'])
def test_local_prelaunch_failure_has_recoverable_terminal_and_allows_cleanup(local,monkeypatch,stage):
    from scidiscovery.research_loop import configuration_updates,execution,local_experiments,protocol
    root,script,config,path=local
    attempts=[]
    def reject(*args,**kwargs):
        attempts.append(args)
        raise FileNotFoundError(2,'missing executable')
    monkeypatch.setattr(subprocess,'Popen',reject)
    if stage=='preparation':
        monkeypatch.setattr(LocalExecution,'_execution_deadline',lambda *args:0.)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    call=result['call_id']
    directory=e.Records(config).directory(call)
    assert result['status']=='known_failed' and result['result']['status']=='not_started'
    assert result['returncode'] is None and not (directory/'process.json').exists()
    terminal=c.read(directory/'terminal.json')
    assert terminal['launch_stage']==stage and terminal['launch_sent'] is False
    assert terminal['call_id']==call and terminal['cleanup_confirmed'] is True
    assert ('TimeoutError' if stage=='preparation' else 'FileNotFoundError') in result['public_error']['diagnostic']
    observation=c.read(directory/'execution-observation.json')
    assert e.verify_observation(observation,lambda item:Path(item['path']))=='known_failed'
    assert observation['scientific_outputs']==[]
    # Simulate a stop after terminal publication but before completion.
    (directory/'execution-observation.json').unlink()
    (directory/'completed.json').unlink()
    adapter=e.load(config)
    assert adapter.status(call)=='failed'
    assert e.record_observation(config,adapter,call)['status']=='known_failed'
    monkeypatch.setattr(execution,'record',lambda *_:path.parent)
    monkeypatch.setattr(protocol,'stage_scope',lambda *_:config['scope'])
    monkeypatch.setattr(configuration_updates,'for_job',lambda *_:{})
    (path.parent/'experiment-config.json').write_bytes(path.read_bytes())
    job=dict(step=2,role='W',experiment_mode='local')
    assert local_experiments.cleanup(path.parent,job)=='observed_group_cleaned'
    assert len(attempts)==int(stage=='spawn')


def test_local_prelaunch_missing_snapshot_preserves_integrity_error(local,monkeypatch):
    root,script,config,_=local
    execute=LocalExecution._execute
    def lose_snapshot(self,call_id,accepted):
        # The submission owner already verified the snapshot before dispatch.
        (self.records.directory(call_id)/'inputs'/accepted['entry']).unlink()
        execute(self,call_id,accepted)
    monkeypatch.setattr(LocalExecution,'_execute',lose_snapshot)
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**kw:pytest.fail('Invalid snapshot must not launch'))
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root)))
    assert result['accepted'] is True and result['status']=='integrity_error'
    assert result['public_error']['code']=='IntegrityError'
    assert 'Accepted scientific input original' in result['public_error']['diagnostic']
    call=result['call_id']
    adapter=e.load(config)
    directory=adapter.records.directory(call)
    accepted=adapter.records.accepted(call)
    assert adapter.lookup_submission(e.LocalFileDescriptor.model_validate(accepted['prepared']))==(call,'unknown')
    assert not any((directory/name).exists() for name in (
        'process.json','terminal.json','completed.json','submission.json','execution-observation.json'))


def test_missing_process_and_terminal_receipts_return_unconfirmed_startup(local,monkeypatch):
    root,script,config,_=local
    monkeypatch.setattr(LocalExecution,'_execute',lambda *args:None)
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    assert result['status']=='unknown'
    assert result['public_error']['code']=='local_startup_unconfirmed'
    adapter=e.load(config)
    detail=adapter.status_details(result['call_id'])
    assert detail['state']=='unknown' and detail['public_error']==result['public_error']
    directory=e.Records(config).directory(result['call_id'])
    assert not (directory/'process.json').exists() and not (directory/'terminal.json').exists()
    assert not (directory/'execution-observation.json').exists()


@pytest.mark.process_e2e
def test_new_explicit_local_run_proceeds_after_missing_original_terminal(local,monkeypatch):
    root,script,config,_=local
    with monkeypatch.context() as patch:
        patch.setattr(LocalExecution,'_execute',lambda *args:None)
        unknown=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=[]))
    old=e.Records(config).directory(unknown['call_id'])
    original={name:(old/name).read_bytes() for name in ('accepted.json','submission.json')}
    assert unknown['status']=='unknown' and unknown['public_error']['code']=='local_startup_unconfirmed'
    script.write_text('print("new independent request")\n')
    result=e.dispatch(config,script,command_options=dict(experiment_directory=str(root),arguments=['new-experiment']))
    assert result['status']=='known_success' and result['call_id']!=unknown['call_id']
    assert len(e.Records(config).calls())==2
    assert all((old/name).read_bytes()==raw for name,raw in original.items())
    assert e.load(config).result(unknown['call_id'])['public_error']==unknown['public_error']
