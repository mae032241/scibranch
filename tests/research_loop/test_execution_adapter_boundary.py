"""Non-domain adapter contracts; no model, solver or external transport."""
import copy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from execution_fixtures import DifferentExternalIdentity, execution_registry, remote_registry
from scidiscovery.research_loop import candidate_audit, contracts as c, experiments as e, generic_results, history, protocol


def scope():
    return dict(handoff_protocol=protocol.CURRENT,step=2,role='W',job_ref=dict(path='/fixture/jobs/002.json'),
        execution_key=dict(path='/fixture/native-evidence/002/native-intent.json'),mechanism_ref='h001.m1')


def test_new_terminal_freezes_public_fields_and_same_named_native_json(tmp_path,remote_registry,monkeypatch,capsys):
    monkeypatch.setattr(DifferentExternalIdentity,'remote_path',lambda self,call:self.records.directory(call)/'row.json')
    public_calls=[]
    def public(self,result):
        public_calls.append(result['call_id'])
        return dict(status=result['status'],call_id=result['call_id'],evaluation_key=None,projection_number=len(public_calls),
            observations=dict(arbitrary_metric=0.75,replicates=[0.7,0.8]))
    monkeypatch.setattr(DifferentExternalIdentity,'public_result',public)
    import execution_fixtures
    original_collect=DifferentExternalIdentity.collect_original
    original_result=DifferentExternalIdentity.result
    def result(self,call):
        if (self.records.directory(call)/'execution-observation.json').exists():
            raise AssertionError('A terminal must use its frozen completed original')
        return original_result(self,call)
    monkeypatch.setattr(DifferentExternalIdentity,'result',result)
    def collect(self,call):
        descriptors=original_collect(self,call)
        private=self.records.directory(call)/'host-private';private.write_bytes(b'PRIVATE-NATIVE-SECRET')
        return (*descriptors,e.LocalFileDescriptor(name='private',local_path=str(private),
            size_bytes=private.stat().st_size,media_type='application/octet-stream'))
    monkeypatch.setattr(DifferentExternalIdentity,'collect_original',collect)
    def selected(descriptors,*,projection_directory):
        return tuple(item for item in descriptors if item.name=='original')
    monkeypatch.setattr(execution_fixtures,'REMOTE_REGISTRATION',replace(execution_fixtures.REMOTE_REGISTRATION,
        scientific_outputs=selected,projection_contract='laboratory.public-projections.v1'))
    config=e.freeze(dict(record_dir=str(tmp_path/'records'),scope=scope(),admission=dict(version=1,mode='hard')),
        'remote_execution:fixture')
    payload=tmp_path/'payload';payload.write_bytes(b'opaque input')
    config_path=tmp_path/'config.json';c.write(config_path,config)
    assert e.main(['--config',str(config_path),'run','--payload',str(payload)])==0
    reply=json.loads(capsys.readouterr().out)
    directory=e.Records(config).directory(reply['call_id'])
    observed=c.read(directory/'execution-observation.json')
    completed=c.read(Path(observed['completed']['path']))
    expected=observed['public_result']
    assert all(reply.get(key)==value for key,value in expected.items())
    assert len(public_calls)==1
    assert {'engineering_check','feedback','handoff'} <= set(reply)
    assert reply['engineering_check']['status']=='unsupported'
    assert e.scientific_result(config,c.read(directory/'accepted.json'),completed,observed)==expected
    assert e._run_view(expected)==expected
    assert [item['name'] for item in observed['scientific_outputs']]==['original']
    assert len(observed['outputs'])==2
    assert 'PRIVATE-NATIVE-SECRET' not in json.dumps(reply)
    def unavailable(*args,**kwargs):raise AssertionError('A frozen terminal must not load a provider')
    monkeypatch.setattr(e,'registration',unavailable)
    assert e.verify_observation(observed,lambda proof:Path(proof['path']))=='known_success'
    assert e.scientific_result(config,{},completed,observed)==expected
    assert e.scientific_outputs(config,observed)[0].name=='original'


def test_legacy_terminal_public_reader_does_not_load_new_projection(monkeypatch):
    monkeypatch.setattr(e,'registration',lambda *args:pytest.fail('legacy result must not load a provider'))
    completed=dict(status='known_success',returncode=0,private_native=dict(val_score=999))
    assert e.scientific_result(dict(execution_interface={}),{},completed,{})==dict(status='known_success',returncode=0)


def test_first_managed_candidate_audit_matches_only_exact_artifact(tmp_path,monkeypatch):
    artifact=dict(path='outputs/specimen.dat',name='specimen.dat',size_bytes=8,
        snapshot='host-history/objects/specimen',retention='archived')
    declaration=dict(artifact='artifacts/specimen.dat',label='declared specimen')
    call=dict(call_id='call-alpha',scope=scope(),status='known_success',result_protocol=e.LOCAL_RESULT_PROTOCOL,
        completed=dict(path='completed.json',size_bytes=10,retention='archived'),outputs=[artifact],
        execution=dict(result=dict(status='available',metrics=[],outputs=[dict(path=declaration['artifact'])],candidates=[declaration])))
    candidate=generic_results.candidates([call])[0]
    records=[dict(step=2,observation=dict(candidates=[candidate],managed_calls=[call],contexts=[]))]
    directory=tmp_path/'audit';directory.mkdir()
    binding=dict(source=dict(objects=dict(artifact=dict(path='outputs/specimen.dat',size_bytes=8))))
    c.write(directory/'binding.json',binding)
    outcome=dict(candidate_id=candidate['id'],binding_ref='bound',result=dict(status='audited'))
    monkeypatch.setattr(candidate_audit,'public_receipt',lambda root,ref:None)
    monkeypatch.setattr(candidate_audit,'_outcome',lambda root,step:outcome)
    monkeypatch.setattr(candidate_audit,'_directory',lambda root,step:directory)
    monkeypatch.setattr(candidate_audit.configuration_updates,'for_step',lambda root,step:dict(delivery_policy=dict(adapter=dict(adapter='/provider.py'))))
    refs=[dict(step=3)]
    assert candidate_audit.project_receipts(tmp_path,records,refs)[0]['qualification']=='passed'
    changed=copy.deepcopy(binding);changed['source']['objects']['artifact']['path']='host-history/objects/other'
    (directory/'binding.json').unlink();c.write(directory/'binding.json',changed)
    assert candidate_audit.project_receipts(tmp_path,records,refs)[0]['qualification']=='artifact_scope_unknown'


def retirement_packet(tmp_path):
    call='call-alpha';data=b'opaque prepared';source=tmp_path/'source.py';source.write_bytes(data)
    prepared_path=tmp_path/'package';prepared_path.write_bytes(data)
    prepared=dict(name=call,local_path=str(prepared_path),size_bytes=len(data),media_type='application/octet-stream')
    contract=dict(e.RETIREMENT_CONTRACT,backend_protocol=dict(native='fence-receipt-zeta'))
    raw=e.encoded(contract)
    capability=dict(key=e.RETIREMENT_KEY,kind='execution_recovery',schema_id=e.RETIREMENT_SCHEMA,
        payload_schema_version=1,media_type='application/json',size_bytes=len(raw))
    interface=dict(executor='laboratory:opaque',public_capabilities=[capability])
    authority=tmp_path/'authority.json';c.write(authority,dict(call_id=call))
    accepted=dict(call_id=call,scope=scope(),native_attempt=None,mechanism_binding=None,interface=interface,
        prepared=prepared,script=e.proof(source),execution_authority=e.proof(authority))
    c.write(tmp_path/'accepted.json',accepted)
    native=tmp_path/'unusual-native-receipt';native.write_bytes(b'NEVER-ADMITTED ZETA 73\n')
    originals=[e.proof(native)]
    assertion=dict(version=1,kind='permanent_not_submitted',call_id=call,scope=scope(),accepted=e.proof(tmp_path/'accepted.json'),
        prepared=prepared,authority=e.proof(authority),native_originals=originals)
    c.write(tmp_path/'assertion.json',assertion)
    return dict(assertion,version=2,interface=interface,capability=capability,contract=contract,
        native_attempt=None,mechanism_binding=None,assertion=e.proof(tmp_path/'assertion.json'),dispatch_intent=None)


@pytest.mark.parametrize('device_offset', [0, 1])
def test_non_domain_retirement_is_offline_and_identity_bound(tmp_path,monkeypatch,device_offset):
    packet=retirement_packet(tmp_path)
    proof=e.proof

    def observed_proof(*args, **kwargs):
        reference=proof(*args, **kwargs)
        reference['file_stat'][0]+=device_offset
        return reference

    monkeypatch.setattr(e,'proof',observed_proof)
    monkeypatch.setattr(e,'registration',lambda *args:pytest.fail('v2 retirement must not load any provider'))
    assert e.verify_retirement(packet,lambda proof:Path(proof['path']))['call_id']=='call-alpha'
    for field,replacement in [('call_id','other'),('scope',dict(step=999)),('authority',packet['accepted']),
            ('prepared',dict(packet['prepared'],name='other'))]:
        changed=dict(packet,**{field:replacement})
        with pytest.raises(e.IntegrityError):e.verify_retirement(changed,lambda proof:Path(proof['path']))
    (tmp_path/'unusual-native-receipt').write_bytes(b'CHANGED')
    with pytest.raises(e.IntegrityError):e.verify_retirement(packet,lambda proof:Path(proof['path']))


@pytest.mark.process_e2e
def test_cov_prepare_defaults_produce_a_readable_observer(tmp_path,execution_registry):
    import sys
    from ledger_fixture import lineage as native_observer
    from scidiscovery.research_loop import research_config
    root=tmp_path/'instance';public=tmp_path/'public';public.mkdir()
    objective=public/'objective';objective.write_text('Read the declared public fixture only.')
    options=dict(root=root,objective=objective,public_root=public,launcher=['custom'],model='no-model',
        reasoning_effort='high',search_policy=None,max_tokens=1000,max_seconds=60,max_steps=4,
        execution_config=dict(executor='ledger_fixture:experiment',configuration=dict(run_argv=[sys.executable],
            runs_root=str(root/'runs'),evaluation_key='public-fixture',receipt_channel='backend_file')))
    settings=research_config.prepare(**options)
    observer=settings['history_observer']
    assert observer['config']==dict(runs='runs',calls='project/nodes',evaluation_key='public-fixture')
    value=history.read_adapter(observer,dict(root=str(root),step=1,config=observer['config'],materials=[],known_candidates=[],known_contexts=[]))
    assert value['coverage']['status']=='complete' and value['contexts']==[]
    conflicting=dict(options,root=tmp_path/'conflict',history_observer=dict(adapter=str(Path(native_observer.__file__).resolve()),
        contract_version=2,config=dict(runs='wrong',calls='project/nodes',evaluation_key='public-fixture')))
    conflicting['execution_config']=dict(options['execution_config'],configuration=dict(options['execution_config']['configuration'],
        runs_root=str(tmp_path/'conflict/runs')))
    with pytest.raises(ValueError,match='conflicts'):research_config.normalize(conflicting)


def test_load_rejects_registered_plugin_missing_validate_request(tmp_path, monkeypatch):
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginContribution, RuntimePluginFactory

    class CompleteAdapter(DifferentExternalIdentity):
        pass

    class IncompleteAdapter(DifferentExternalIdentity):
        validate_request = None

    complete = ExecutionInterfaceRegistration('incomplete_fixture', '1', RuntimePluginFactory(
        lambda context: RuntimePluginContribution(
            execution_adapters={'fixture': CompleteAdapter(json.loads(context.config_bytes))})))
    incomplete = ExecutionInterfaceRegistration('incomplete_fixture', '1', RuntimePluginFactory(
        lambda context: RuntimePluginContribution(
            execution_adapters={'fixture': IncompleteAdapter(json.loads(context.config_bytes))})))

    config_path = tmp_path / 'config.json'
    base = dict(record_dir=str(tmp_path / 'records'), scope=scope(), admission=dict(version=1, mode='hard'))
    monkeypatch.setattr(e, 'registration', lambda executor: (complete, 'fixture'))
    frozen = e.freeze(base, 'incomplete_fixture:fixture', path=config_path)

    monkeypatch.setattr(e, 'registration', lambda executor: (incomplete, 'fixture'))
    with pytest.raises(e.UnsupportedExecution, match=r'Implementation does not provide the managed execution interface.*validate_request'):
        e.freeze(base, 'incomplete_fixture:fixture', path=config_path)
    with pytest.raises(e.UnsupportedExecution, match=r'Implementation does not provide the managed execution interface.*validate_request'):
        e.load(frozen, path=config_path)


@pytest.mark.parametrize('dir_kind', ['nonexistent', 'script_outside', 'contains_records'])
def test_local_invalid_experiment_dir_with_retiring_research_preserves_state(
        tmp_path, execution_registry, monkeypatch, capsys, dir_kind):
    import sys
    from scidiscovery.research_loop import worker_research
    from scidiscovery.research_loop.local_experiments import LocalExecution

    records = tmp_path / 'records'
    config_path = tmp_path / 'config.json'
    config = e.freeze(dict(
        admission=dict(version=1, mode='hard'),
        record_dir=str(records),
        scope=dict(
            handoff_protocol=protocol.CURRENT,
            step=2,
            role='W',
            job_ref=dict(path=str(tmp_path / 'jobs/002.json')),
            execution_key=dict(path=str(tmp_path / 'jobs/002.json')),
            mechanism_ref=None,
        ),
        run_argv=[sys.executable],
        max_seconds=10,
        worker_research_enabled=True,
        worker_research_goal_id='goal-local-preflight',
        worker_research_seed=[],
    ), 'local_execution:command', path=config_path)
    config_path.write_text(json.dumps(config), encoding='utf-8')

    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'base', '--question', 'Base?']) == 0
    declared = json.loads(capsys.readouterr().out)
    assert declared['research']['revision'] == 1
    research_path = records / 'research.json'
    before_bytes = research_path.read_bytes()

    script_dir = tmp_path / 'exp'
    script_dir.mkdir()
    script = script_dir / 'run.py'
    script.write_text('print("ok")\n', encoding='utf-8')
    research_file = tmp_path / 'retire-base.json'
    research_file.write_text(json.dumps(dict(
        declarations=[
            dict(action='retire', mechanism_ref='w002.base'),
            dict(action='declare', mechanism_ref='w002.next', question='Follow-up?'),
        ],
        mechanism_ref='w002.next',
        experiment_question=dict(question='Does follow-up work?', change_criterion='Switch if improved.'),
    )), encoding='utf-8')

    if dir_kind == 'nonexistent':
        bad_dir = tmp_path / 'missing-dir'
    elif dir_kind == 'script_outside':
        bad_dir = tmp_path / 'other-dir'
        bad_dir.mkdir()
    else:
        bad_dir = tmp_path

    launches = []
    monkeypatch.setattr(LocalExecution, 'submit', lambda self, prepared: launches.append(prepared))
    monkeypatch.setattr(LocalExecution, '_execute', lambda self, *args, **kwargs: launches.append(args))

    code = e.main([
        '--config', str(config_path), 'run',
        '--script', str(script),
        '--experiment-dir', str(bad_dir),
        '--research', str(research_file),
    ])
    reply = json.loads(capsys.readouterr().out)
    assert code == 2
    assert reply['status'] == 'caller_error' and reply['accepted'] is False
    assert launches == []
    assert e.Records(config).calls() == []
    assert research_path.read_bytes() == before_bytes
    assert not (records / 'research/000002.json').exists()
    state = worker_research.load(config)
    assert state['revision'] == 1
    assert state['mechanisms']['w002.base']['status'] == 'active'
    assert 'w002.next' not in state['mechanisms']


def test_harbor_invalid_experiment_dir_with_retiring_research_preserves_state(tmp_path, monkeypatch, capsys):
    from harbor_execution.config import configure as harbor_configure
    from harbor_execution.experiments import REGISTRATION as HARBOR_REGISTRATION
    from scidiscovery.research_loop import worker_research

    monkeypatch.setattr(e, 'registration', lambda executor: (HARBOR_REGISTRATION, 'experiment'))
    launches = []

    class NoLaunchBackend:
        def __init__(self, cfg):
            pass

        def launch(self, *args, **kwargs):
            launches.append((args, kwargs))
            raise AssertionError('Invalid Harbor --experiment-dir must not launch backend')

    monkeypatch.setattr('harbor_execution.experiments.DockerBackend', NoLaunchBackend)

    records = tmp_path / 'records'
    config_path = tmp_path / 'harbor-config.json'
    config = e.freeze(dict(
        harbor_configure(dict(container_id='a' * 64, container_root='/tmp/scid-harbor'), None, binding='experiment'),
        record_dir=str(records),
        scope=dict(
            handoff_protocol=protocol.CURRENT,
            step=2,
            role='W',
            job_ref=dict(path=str(tmp_path / 'jobs/002.json')),
            execution_key=dict(path=str(tmp_path / 'jobs/002.json')),
            mechanism_ref=None,
        ),
        admission=dict(version=1, mode='hard'),
        worker_research_enabled=True,
        worker_research_goal_id='goal-harbor-preflight',
        worker_research_seed=[],
    ), 'harbor_execution:experiment', path=config_path)
    config_path.write_text(json.dumps(config), encoding='utf-8')

    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'base', '--question', 'Base?']) == 0
    capsys.readouterr()
    research_path = records / 'research.json'
    before_bytes = research_path.read_bytes()

    script = tmp_path / 'code/run.py'
    script.parent.mkdir()
    script.write_text('print("ok")\n', encoding='utf-8')
    bad_dir = tmp_path / 'experiments/x'
    bad_dir.mkdir(parents=True)
    research_file = tmp_path / 'retire-base.json'
    research_file.write_text(json.dumps(dict(
        declarations=[
            dict(action='retire', mechanism_ref='w002.base'),
            dict(action='declare', mechanism_ref='w002.next', question='Follow-up?'),
        ],
        mechanism_ref='w002.next',
        experiment_question=dict(question='Does follow-up work?', change_criterion='Switch if improved.'),
    )), encoding='utf-8')

    code = e.main([
        '--config', str(config_path), 'run',
        '--script', str(script),
        '--experiment-dir', str(bad_dir),
        '--research', str(research_file),
    ])
    reply = json.loads(capsys.readouterr().out)
    assert code == 2
    assert reply['status'] == 'caller_error' and reply['accepted'] is False
    assert '--experiment-dir' in reply['note']
    assert launches == []
    assert e.Records(config).calls() == []
    assert research_path.read_bytes() == before_bytes
    assert not (records / 'research/000002.json').exists()
    state = worker_research.load(config)
    assert state['revision'] == 1
    assert state['mechanisms']['w002.base']['status'] == 'active'
    assert 'w002.next' not in state['mechanisms']


def test_adapters_reuse_preflight_without_revalidating(tmp_path, execution_registry, monkeypatch):
    import sys
    from docker_execution.config import configure as docker_configure
    from docker_execution.experiments import DockerExecution
    from scidiscovery.operations.execution import LocalFileDescriptor
    from scidiscovery.research_loop.local_experiments import LocalExecution
    from tcad_artifact.managed_execution import TCADManagedExecution

    root = tmp_path.resolve()
    exp_dir = root / 'exp'
    exp_dir.mkdir()
    script = exp_dir / 'run.py'
    script.write_text('print("ok")\n', encoding='utf-8')
    payload = LocalFileDescriptor(name='0001-call', local_path=str(script),
        size_bytes=script.stat().st_size, media_type='text/x-python')

    # LocalExecution standalone: acceptance_metadata reuses preflight without calling validate_request again.
    local_cfg = e.freeze(dict(
        admission=dict(version=1, mode='hard'),
        record_dir=str(root / 'local-records'),
        scope=scope(),
        run_argv=[sys.executable],
        max_seconds=10,
    ), 'local_execution:command')
    local_adapter = e.load(local_cfg)
    local_options = dict(arguments=['--flag'], experiment_directory=str(exp_dir))
    local_preflight = local_adapter.validate_request(command_options=local_options)
    monkeypatch.setattr(local_adapter, 'validate_request',
        lambda **kwargs: pytest.fail('LocalExecution.acceptance_metadata re-ran validate_request'))
    local_meta = local_adapter.acceptance_metadata(payload, command_options=local_options, preflight=local_preflight)
    assert local_meta['command'][-1] == '--flag'
    assert local_meta['experiment_directory'] == str(exp_dir)

    # LocalExecution frozen-code: acceptance_metadata reuses preflight while preserving source_script.
    work = c.workspace(root, 2)
    work.mkdir(parents=True)
    export = root / 'export/run.py'
    export.parent.mkdir()
    export.write_text('print("frozen")\n', encoding='utf-8')
    export_payload = LocalFileDescriptor(name='0002-call', local_path=str(export),
        size_bytes=export.stat().st_size, media_type='text/x-python')
    code_adapter = LocalExecution.__new__(LocalExecution)
    code_adapter.config = dict(run_argv=[sys.executable], scope=dict(step=2),
        record_dir=str(root / 'host-runtime/experiment-control/002/records'))
    code_preflight = code_adapter.validate_request(frozen_code=True)
    assert code_preflight == {}
    monkeypatch.setattr(code_adapter, 'validate_request',
        lambda **kwargs: pytest.fail('LocalExecution.acceptance_metadata re-ran validate_request for frozen code'))
    logical_source = work / 'code/run.py'
    facts = dict(root=root, work=work, job=dict(step=2, role='W',
        global_materials=[], direct_refs=[], direct_materials=[], selected_inputs=[]))
    code_meta = code_adapter.acceptance_metadata(export_payload,
        command_options=dict(source_script=str(logical_source)),
        _code_version=dict(version=1), client_facts=facts, preflight=code_preflight)
    assert code_meta['source_script'] == str(logical_source)
    assert code_meta['command'][code_meta['script_index']] == str(logical_source)

    # DockerExecution (shared with HarborExecution): acceptance_metadata reuses preflight.
    docker_cfg = dict(
        docker_configure(dict(container_id='a' * 64, container_root='/tmp/scid-docker'), None, binding='experiment'),
        record_dir=str(root / 'docker-records'),
        scope=scope(),
        admission=dict(version=1, mode='hard'),
    )
    docker_adapter = DockerExecution(docker_cfg, backend=object())
    docker_options = dict(arguments=['--step', '2'], timeout_seconds=5)
    docker_preflight = docker_adapter.validate_request(command_options=docker_options)
    monkeypatch.setattr(docker_adapter, 'validate_request',
        lambda **kwargs: pytest.fail('DockerExecution.acceptance_metadata re-ran validate_request'))
    docker_meta = docker_adapter.acceptance_metadata(payload, command_options=docker_options, preflight=docker_preflight)
    assert docker_meta['arguments'] == ['--step', '2']
    assert docker_meta['timeout_seconds'] == 5

    # TCADManagedExecution: command_options raises CommandOptionsError; preflight=True skips re-validation.
    tcad_adapter = TCADManagedExecution.__new__(TCADManagedExecution)
    tcad_adapter.records = e.Records(dict(record_dir=str(root / 'tcad-records'), scope=scope()))
    with pytest.raises(e.CommandOptionsError, match='--experiment-dir or script arguments'):
        tcad_adapter.validate_request(command_options=dict(arguments=['--x']))
    with pytest.raises(e.UnsupportedExecution, match='candidate parent semantics'):
        tcad_adapter.validate_request(parent='W001-C001')
    tcad_preflight = tcad_adapter.validate_request()
    assert tcad_preflight is True
    monkeypatch.setattr(tcad_adapter, '_original_interface', lambda: {})
    monkeypatch.setattr(tcad_adapter, '_preparation', lambda desc: dict(authority=dict(path='auth'), target=dict(t=1)))
    monkeypatch.setattr(tcad_adapter, 'validate_request',
        lambda **kwargs: pytest.fail('TCADManagedExecution.acceptance_metadata re-ran validate_request'))
    tcad_meta = tcad_adapter.acceptance_metadata(payload, preflight=tcad_preflight)
    assert tcad_meta['execution_authority'] == dict(path='auth')


@pytest.mark.parametrize('adapter_kind, refusal_point', [
    ('cov', 'metadata'),
    ('docker', 'metadata'),
    ('docker', 'accept'),
    ('harbor', 'accept'),
])
def test_local_prepare_adapters_refusal_preserves_research_and_ledger(
        tmp_path, execution_registry, monkeypatch, capsys, adapter_kind, refusal_point):
    import sys
    from ledger_fixture import receipt as cov_receipt
    from ledger_fixture.experiments import LedgerExecution
    from docker_execution.config import configure as docker_configure
    from docker_execution.experiments import DockerExecution, REGISTRATION as DOCKER_REGISTRATION
    from harbor_execution.config import configure as harbor_configure
    from harbor_execution.experiments import HarborExecution, REGISTRATION as HARBOR_REGISTRATION
    from scidiscovery.research_loop import submission_ledger, worker_research
    from scidiscovery.research_loop.local_experiments import LocalExecution

    assert LocalExecution.prepare_has_external_effects is False
    assert LedgerExecution.prepare_has_external_effects is False
    assert DockerExecution.prepare_has_external_effects is False
    assert HarborExecution.prepare_has_external_effects is False

    root = tmp_path.resolve()
    records = root / 'records'
    config_path = root / f'{adapter_kind}-config.json'
    common_scope = dict(
        handoff_protocol=protocol.CURRENT,
        step=2,
        role='W',
        job_ref=dict(path=str(root / 'jobs/002.json')),
        execution_key=dict(path=str(root / 'jobs/002.json')),
        mechanism_ref=None,
    )
    launches = []

    class NoLaunchBackend:
        def __init__(self, cfg):
            pass

        def launch(self, *args, **kwargs):
            launches.append((args, kwargs))
            raise AssertionError('Refused dispatch must not launch backend')

    if adapter_kind == 'cov':
        runs_root = root / 'runs'
        runs_root.mkdir()
        op = e.operator_configuration(dict(
            executor='ledger_fixture:experiment',
            configuration=dict(
                run_argv=[sys.executable],
                runs_root=str(runs_root),
                evaluation_key='public-fixture',
                receipt_channel='backend_file',
            ),
        ))
        base_cfg = dict(op['configuration'])
        base_cfg.setdefault('max_seconds', 10)
        executor = 'ledger_fixture:experiment'
        monkeypatch.setattr(LedgerExecution, 'submit', lambda self, prepared: launches.append(prepared))
        monkeypatch.setattr(LedgerExecution, '_execute', lambda self, *args, **kwargs: launches.append(args))
    elif adapter_kind == 'docker':
        monkeypatch.setattr(e, 'registration', lambda ex: (DOCKER_REGISTRATION, 'experiment'))
        monkeypatch.setattr('docker_execution.experiments.DockerBackend', NoLaunchBackend)
        base_cfg = docker_configure(dict(container_id='a' * 64, container_root='/tmp/scid-docker'), None, binding='experiment')
        executor = 'docker_execution:experiment'
    else:
        monkeypatch.setattr(e, 'registration', lambda ex: (HARBOR_REGISTRATION, 'experiment'))
        monkeypatch.setattr('harbor_execution.experiments.DockerBackend', NoLaunchBackend)
        base_cfg = harbor_configure(dict(container_id='a' * 64, container_root='/tmp/scid-harbor'), None, binding='experiment')
        executor = 'harbor_execution:experiment'

    config = e.freeze(dict(
        base_cfg,
        record_dir=str(records),
        scope=common_scope,
        admission=dict(version=1, mode='hard'),
        worker_research_enabled=True,
        worker_research_goal_id=f'goal-{adapter_kind}-{refusal_point}',
        worker_research_seed=[],
    ), executor, path=config_path)
    config_path.write_text(json.dumps(config), encoding='utf-8')

    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'base', '--question', 'Base?']) == 0
    capsys.readouterr()
    research_path = records / 'research.json'
    before_bytes = research_path.read_bytes()

    script = root / 'code/run.py'
    script.parent.mkdir(parents=True)
    script.write_text('print("ok")\n', encoding='utf-8')
    research_file = root / 'retire-base.json'
    research_file.write_text(json.dumps(dict(
        declarations=[
            dict(action='retire', mechanism_ref='w002.base'),
            dict(action='declare', mechanism_ref='w002.next', question='Follow-up?'),
        ],
        mechanism_ref='w002.next',
        experiment_question=dict(question='Does follow-up work?', change_criterion='Switch if improved.'),
    )), encoding='utf-8')

    prepare_calls = []
    if adapter_kind == 'cov':
        orig_prepare = LocalExecution.prepare

        def track_prepare(self, payload, **kwargs):
            prepare_calls.append(payload.name)
            return orig_prepare(self, payload, **kwargs)

        monkeypatch.setattr(LocalExecution, 'prepare', track_prepare)
        monkeypatch.setattr(cov_receipt, 'profile', lambda argv, channel: (_ for _ in ()).throw(
            ValueError('cov_receipt.profile rejected test runner')))
    else:
        orig_prepare = DockerExecution.prepare

        def track_prepare(self, payload, **kwargs):
            prepare_calls.append(payload.name)
            return orig_prepare(self, payload, **kwargs)

        monkeypatch.setattr(DockerExecution, 'prepare', track_prepare)
        if refusal_point == 'metadata':
            monkeypatch.setattr(DockerExecution, 'acceptance_metadata',
                lambda self, *args, **kwargs: (_ for _ in ()).throw(e.CallerError('Refused during acceptance_metadata')))
        else:
            review_calls = []

            def paused_on_accept(cfg):
                review_calls.append(cfg['scope']['step'])
                if len(review_calls) == 1:
                    return dict(requested=False, reason=None, enforced=False, inflight_usage_unknown=True)
                return dict(
                    requested=True,
                    reason='User pause prevents new W declarations and scientific execution',
                    enforced=True,
                    inflight_usage_unknown=True,
                )

            monkeypatch.setattr(e, 'review_status', paused_on_accept)

    ledger = submission_ledger.SubmissionLedger(root / 'host-runtime/submission-ledger.sqlite')
    run_args = ['run', '--script', str(script), '--research', str(research_file)]
    if adapter_kind == 'cov':
        run_args.append('--new-plan')
    req_bytes = (json.dumps(dict(submission_ref='S001', arguments=run_args), sort_keys=True) + '\n').encode('utf-8')
    created, _ = ledger.reserve(
        2, 'S001', attempt=0, command='run',
        request_bytes=req_bytes,
        config_sha256=submission_ledger.canonical_sha256(config),
    )
    assert created is True
    ctx = e.SubmissionLedgerContext(ledger=ledger, step=2, submission_ref='S001', attempt=0)

    with e.submission_ledger_context(ctx):
        code = e.main(['--config', str(config_path), *run_args])
    reply = json.loads(capsys.readouterr().out)

    assert len(prepare_calls) == 1
    assert code == 2
    if refusal_point == 'accept':
        assert reply['status'] == 'review_required' and reply['accepted'] is False
    elif adapter_kind == 'docker':
        assert reply['status'] == 'caller_error' and reply['accepted'] is False
    else:
        assert reply['status'] == 'unresolved'
    assert launches == []
    assert e.Records(config).calls() == []
    assert research_path.read_bytes() == before_bytes
    assert not (records / 'research/000002.json').exists()
    state = worker_research.load(config)
    assert state['revision'] == 1
    assert state['mechanisms']['w002.base']['status'] == 'active'
    assert 'w002.next' not in state['mechanisms']
    row = ledger.get(2, 'S001')
    assert row is not None and row['call_id'] is None and row['state'] == 'pending'


@pytest.mark.parametrize('case', ['invalid_json', 'invalid_schema', 'socket_transport'])
def test_tcad_invalid_payload_or_socket_with_retiring_research_preserves_state_and_ledger(
        tmp_path, monkeypatch, capsys, case):
    from types import SimpleNamespace
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginContribution, RuntimePluginFactory
    from scidiscovery.research_loop import submission_ledger, worker_research
    from tcad_artifact.managed_execution import TCADManagedExecution

    root = tmp_path.resolve()
    records = root / 'records'
    config_path = root / 'tcad-config.json'
    gate_calls = []

    def forbidden_gate(*args, **kwargs):
        gate_calls.append((args, kwargs))
        raise AssertionError('TCAD P3 gate must not be called before payload validation')

    fake_backend = SimpleNamespace(
        config=SimpleNamespace(),
        prepare=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('TCAD backend prepare must not be called before payload validation')),
    )
    monkeypatch.setattr('tcad_artifact.command_adapter.bundled_ssh_configuration', lambda cfg: None)

    def build(context):
        body = json.loads(context.config_bytes)
        if context.frozen_execution_interface is not None:
            body = dict(body, execution_interface=dict(context.frozen_execution_interface))
        return RuntimePluginContribution(execution_adapters={
            'tcad': TCADManagedExecution(body, fake_backend, gate=forbidden_gate),
        })

    registration = ExecutionInterfaceRegistration(
        'tcad_execution', '1', RuntimePluginFactory(build),
        scientific_outputs=TCADManagedExecution.scientific_outputs,
        scientific_source=TCADManagedExecution.scientific_source,
        projection_contract='tcad.public-projections.v2',
    )
    monkeypatch.setattr(e, 'registration', lambda executor: (registration, 'tcad'))

    if case == 'socket_transport':
        transport_cfg = dict(transport='socket', socket_path=str(root / 'tcad.sock'))
    else:
        cmd_cfg = root / 'cmd-config.json'
        cmd_cfg.write_text('{}\n', encoding='utf-8')
        transport_cfg = dict(transport='command', command_config_path=str(cmd_cfg))

    config = e.freeze(dict(
        transport_cfg,
        record_dir=str(records),
        scope=dict(
            handoff_protocol=protocol.CURRENT,
            step=2,
            role='W',
            job_ref=dict(path=str(root / 'jobs/002.json')),
            execution_key=dict(path=str(root / 'jobs/002.json')),
            mechanism_ref=None,
        ),
        admission=dict(version=1, mode='hard'),
        max_seconds=10,
        worker_research_enabled=True,
        worker_research_goal_id=f'goal-tcad-{case}',
        worker_research_seed=[],
    ), 'tcad_execution:tcad', path=config_path)
    config_path.write_text(json.dumps(config), encoding='utf-8')

    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'base', '--question', 'Base?']) == 0
    capsys.readouterr()
    research_path = records / 'research.json'
    before_bytes = research_path.read_bytes()

    payload = root / 'package.json'
    if case == 'invalid_json':
        payload.write_text('{not-json', encoding='utf-8')
    else:
        payload.write_text(json.dumps(dict(schema_version=2)), encoding='utf-8')

    research_file = root / 'retire-base.json'
    research_file.write_text(json.dumps(dict(
        declarations=[
            dict(action='retire', mechanism_ref='w002.base'),
            dict(action='declare', mechanism_ref='w002.next', question='Follow-up?'),
        ],
        mechanism_ref='w002.next',
        experiment_question=dict(question='Does follow-up work?', change_criterion='Switch if improved.'),
    )), encoding='utf-8')

    ledger = submission_ledger.SubmissionLedger(root / 'host-runtime/submission-ledger.sqlite')
    run_args = ['run', '--payload', str(payload), '--research', str(research_file)]
    req_bytes = (json.dumps(dict(submission_ref='S001', arguments=run_args), sort_keys=True) + '\n').encode('utf-8')
    created, _ = ledger.reserve(
        2, 'S001', attempt=0, command='run',
        request_bytes=req_bytes,
        config_sha256=submission_ledger.canonical_sha256(config),
    )
    assert created is True
    ctx = e.SubmissionLedgerContext(ledger=ledger, step=2, submission_ref='S001', attempt=0)

    with e.submission_ledger_context(ctx):
        code = e.main(['--config', str(config_path), *run_args])
    reply = json.loads(capsys.readouterr().out)

    assert code == 2
    assert reply['status'] == ('unavailable' if case == 'socket_transport' else 'unresolved')
    assert gate_calls == []
    assert e.Records(config).calls() == []
    assert research_path.read_bytes() == before_bytes
    assert not (records / 'research/000002.json').exists()
    state = worker_research.load(config)
    assert state['revision'] == 1
    assert state['mechanisms']['w002.base']['status'] == 'active'
    assert 'w002.next' not in state['mechanisms']
    row = ledger.get(2, 'S001')
    assert row is not None and row['call_id'] is None and row['state'] == 'pending'


@pytest.mark.parametrize('failure_kind', ['caller_error', 'unsupported_execution'])
def test_non_local_prepare_refusal_keeps_bound_original_and_requires_reconciliation(
        tmp_path, remote_registry, monkeypatch, failure_kind):
    import threading
    from types import SimpleNamespace
    from scidiscovery.research_loop import (
        accepted_budget, execution, experiment_client, research_config, submission_ledger, worker_execution_bridge,
    )

    root = tmp_path.resolve() / 'instance'
    public = tmp_path.resolve() / 'public'
    public.mkdir()
    objective = public / 'objective'
    objective.write_text('Verify non-local prepare refusal preserves its exact original call.\n', encoding='utf-8')
    research_config.prepare(
        root=root,
        objective=objective,
        public_root=public,
        launcher=['custom'],
        model='no-model',
        reasoning_effort='high',
        search_policy=None,
        max_tokens=1000,
        max_seconds=60,
        max_steps=4,
        execution_config=dict(executor='remote_execution:fixture', configuration={}),
    )
    job = c.build_job(root, 1, 'W', [])
    work = c.workspace(root, 1)
    work.mkdir(parents=True, exist_ok=True)
    record = execution.record(root, 1, 0)
    task_ref = c.record_ref(root / 'jobs/001.json')
    accepted_budget.accept_native(root, 1, record, dict(step=1, task_ref=task_ref))

    record_dir = experiment_client.record_directory(root, 1)
    config = e.freeze(dict(
        record_dir=str(record_dir),
        scope=protocol.stage_scope(root, job),
        native_attempt=dict(number=0, execution_key=task_ref),
        admission=dict(version=1, mode='hard'),
        max_seconds=10,
        worker_view_version=1,
    ), 'remote_execution:fixture')
    host_config_path = record / 'experiment-config.json'
    c.write(host_config_path, config)
    c.write(root / 'host-runtime/experiment-control/001/interfaces/000.json', config)
    client = experiment_client.stub(job, 0)
    client_path = work / 'work/experiment-config.json'
    c.write(client_path, client)
    c.write(experiment_client.binding_path(root, job, client_path),
        dict(client=client, configuration=e.proof(host_config_path)))

    script = work / 'code/run.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("non-local payload")\n', encoding='utf-8')

    ledger_file = submission_ledger.ledger_path(root)
    ledger = submission_ledger.SubmissionLedger(ledger_file)
    bound_during_prepare = []

    def fail_prepare(self, payload, *, preparation_profile, exchange_directory):
        row = ledger.get(1, 'S001')
        assert row is not None and row['call_id'] == payload.name
        bound_during_prepare.append(row['call_id'])
        if failure_kind == 'caller_error':
            raise e.CallerError('Non-local prepare rejected caller payload')
        raise e.UnsupportedExecution('Non-local prepare unsupported')

    monkeypatch.setattr(DifferentExternalIdentity, 'prepare', fail_prepare)

    sub_dir = work / worker_execution_bridge.SUBMISSION_DIRECTORY
    sub_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    diag_dir = record_dir.parent / 'bridge-diagnostics'
    diag_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    server = SimpleNamespace(
        directory=sub_dir,
        work=work,
        config_path=client_path,
        client=client,
        configuration=config,
        root=root,
        ledger_path=ledger_file,
        config_sha256=submission_ledger.canonical_sha256(config),
        launch=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('Must not launch')),
        environment={},
        diagnostic_clean=lambda text, limit=None: text if limit is None else text[:limit],
        diagnostic=diag_dir / 'latest-error.json',
        record=record,
        identity=execution.identity(root, 1, 0),
        stop=threading.Event(),
    )

    request_bytes = worker_execution_bridge._encoded(
        dict(submission_ref='S001', arguments=['run', '--payload', 'code/run.py'])
    )
    worker_execution_bridge._handle(server, request_bytes)

    assert len(bound_during_prepare) == 1
    assert e.Records(config).calls() == []
    response = json.loads((sub_dir / 'response.json').read_text(encoding='utf-8'))
    row = ledger.get(1, 'S001')
    assert row is not None
    call_id = bound_during_prepare[0]
    assert row['call_id'] == call_id
    assert row['state'] == 'unknown'
    assert response['code'] == 2
    assert response['result']['status'] == 'unknown'
    assert response['result']['call_id'] == call_id
    assert response['result'].get('accepted') is not False
    assert response['result']['handoff']['action'] == 'reconcile_or_stop'
    assert worker_execution_bridge.terminal_caller_error(root, job, record) is None
    original = row
    worker_execution_bridge._handle(server, request_bytes)
    retry = c.read(sub_dir / 'response.json')
    for reference, arguments in [
        ('S002', ['lookup', '--call-id', call_id]),
        ('S003', ['resume', '--submission-ref', 'S001']),
    ]:
        worker_execution_bridge._handle(server, worker_execution_bridge._encoded(
            dict(submission_ref=reference, arguments=arguments)))
        recovered = c.read(sub_dir / 'response.json')
        assert recovered['code'] == 2
        assert recovered['result']['status'] == 'unknown'
        assert recovered['result']['call_id'] == call_id
    assert retry['result']['status'] == 'unknown' and retry['result']['call_id'] == call_id
    assert ledger.get(1, 'S001') == original
    assert bound_during_prepare == [call_id]
