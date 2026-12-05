"""Generic frozen directory inputs; synthetic transport has no Local runtime."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from execution_fixtures import DifferentExternalIdentity, execution_registry
from test_history_handoff import finish
from test_native_execution_inputs import research_file
from scidiscovery.operations.execution import ExecutionInterfaceRegistration, LocalFileDescriptor
from scidiscovery.operations.runtime_plugins import RuntimePluginContribution, RuntimePluginFactory
from scidiscovery.research_loop import (accepted_budget, accepted_prefix, author_closeout, budget, candidate_refs, code_versions, contracts as c, controller,
    delivery, delivery_review, execution, experiment_client, experiments as e, history, local_experiments, native, prompts, protocol, search, stopped_candidates,
    submission_ledger, worker_execution_bridge as bridge, worker_research)


@pytest.fixture
def directory_registry(monkeypatch, execution_registry):
    state=dict(prepared=[],submitted=[],before_prepare=None,probe_metadata={},probe_result={},
        probe_public={},probe_collection=False)

    class DirectoryExecution(DifferentExternalIdentity):
        supports_debug_probe = True
        supports_execution_timeout = True
        @property
        def supports_review_probe(self):return self.config.get('review_probe_support',True)
        @property
        def supports_extract_probe(self):return self.config.get('extract_probe_support',False)
        def __init__(self,config):
            super().__init__(config)
            self.result_protocol=e.LOCAL_RESULT_PROTOCOL if config.get('probe_protocol') else None

        def capabilities(self):
            return ((experiment_client.frozen_code_directory_capability(),)
                if self.config.get('directory_inputs',True) else ())

        def prepare(self,payload,*,preparation_profile,exchange_directory,debug_probe=False,extract_probe=False):
            assert preparation_profile=='research_loop.v1'
            assert exchange_directory==self.records.root
            if self.config.get('extract_probe_only') is True:
                assert debug_probe and extract_probe
            state['prepared'].append(payload)
            if state['before_prepare'] is not None:state['before_prepare'](payload)
            return payload

        def validate_request(self, *, command_options=None, **options):
            return dict(command_options or {})

        def acceptance_metadata(self, payload, **options):
            metadata = super().acceptance_metadata(payload, **options)
            preflight = options['preflight']
            if 'timeout_seconds' in preflight:
                metadata['timeout_seconds'] = preflight['timeout_seconds']
            if 'result_declaration' in preflight:
                metadata['result_declaration'] = preflight['result_declaration']
            metadata.update(state['probe_metadata'])
            return metadata

        def submit(self,payload):
            state['submitted'].append(dict(prepared=payload.model_dump(mode='json'),
                code_version=dict(self.accepted['code_version']),
                entry=Path(payload.local_path).read_bytes(),
                helper=Path(payload.local_path).with_name('helper.py').read_bytes()
                    if self.accepted['code_version']['selection']=='directory' else None))
            if self.result_protocol!=e.LOCAL_RESULT_PROTOCOL:return super().submit(payload)
            call=payload.name
            directory=self.records.directory(call)
            for stream in ('stdout','stderr'):
                (directory/(stream+'.raw')).write_text('transient diagnostic\n' if stream=='stdout' else '')
            remote=dict(call_id=call,scope=self.config['scope'],external_run_id='remote-'+call,
                mechanism_binding=self.accepted.get('mechanism_binding'),status='known_success')
            e.write(self.remote_path(call),remote)
            proofs=[e.proof(directory/'accepted.json'),e.proof(self.remote_path(call)),
                e.proof(directory/'stdout.raw'),e.proof(directory/'stderr.raw')]
            science={}
            if self.accepted.get('debug_probe') is not True:
                artifact=self.artifact_path(call).with_name('model.py')
                artifact.parent.mkdir(parents=True,exist_ok=True)
                artifact.write_bytes(b'# synthetic selected candidate\n')
                artifact.chmod(0o400)
                original=e.proof(artifact)
                proofs.append(original)
                science=dict(outputs=[dict(original,name='model.py')],
                    result=dict(status='available',metrics=[],outputs=[dict(path='artifacts/model.py')],
                        candidates=[dict(artifact='artifacts/model.py')]))
            self.records.publish(call,'completed.json',dict(call_id=call,scope=self.config['scope'],
                mechanism_binding=self.accepted.get('mechanism_binding'),status='known_success',
                note='Synthetic local result contract',proofs=proofs,**science,**state['probe_result']))
            return 'remote-'+call,self.records.state(call)

        def public_result(self,result):
            return dict(super().public_result(result),**state['probe_public'])

        def collect_original(self,call):
            if self.result_protocol!=e.LOCAL_RESULT_PROTOCOL:
                return super().collect_original(call)
            paths=([self.remote_path(call)] if state['probe_collection'] else
                [self.records.directory(call)/(stream+'.raw') for stream in ('stdout','stderr')])
            if self.records.accepted(call).get('debug_probe') is not True:
                paths.insert(0,self.artifact_path(call).with_name('model.py'))
            return tuple(LocalFileDescriptor(name='output-'+str(index),local_path=str(path),
                size_bytes=path.stat().st_size,media_type='text/plain') for index,path in enumerate(paths))

    def build(context):
        config=json.loads(context.config_bytes)
        config['execution_interface']=context.frozen_execution_interface
        return RuntimePluginContribution(execution_adapters={'command':DirectoryExecution(config)})

    registration=ExecutionInterfaceRegistration('directory_fixture','1',RuntimePluginFactory(build))
    original=e.registration
    monkeypatch.setattr(e,'registration',lambda key:
        (registration,'command') if key=='directory_fixture:command' else original(key))
    return state


def _project(tmp_path):
    base=tmp_path/'base-project'
    (base/'src').mkdir(parents=True)
    (base/'data').mkdir()
    (base/'src/main.py').write_text('print("base is not the selected draft")\n')
    (base/'data/context.txt').write_text('Read-only project context.\n')
    git=shutil.which('git',path=os.defpath)
    assert git
    environment=dict(PATH=os.defpath,HOME=os.devnull,XDG_CONFIG_HOME=os.devnull,
        GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,LC_ALL='C',
        GIT_AUTHOR_NAME='Fixture',GIT_AUTHOR_EMAIL='fixture@example.invalid',
        GIT_COMMITTER_NAME='Fixture',GIT_COMMITTER_EMAIL='fixture@example.invalid')
    for command in [('init','--quiet','--object-format=sha1','--template='),
            ('add','--','src/main.py','data/context.txt'),
            ('commit','--quiet','-m','Exact directory fixture base')]:
        subprocess.run([git,'-c','core.hooksPath='+os.devnull,*command],cwd=base,
            env=environment,check=True,capture_output=True,timeout=5)
    return dict(base_root=str(base),editable=['src'],scratch=['build'],outputs=['out'])


def _case(tmp_path,*,project=False,directory_inputs=True,worker_options=None,probe_protocol=False,
        delivery_review_policy=None,extract_probe_support=None):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Synthetic directory input contract only.')
    root=tmp_path/'instance'
    options=(dict(project=_project(tmp_path),native_options=dict(workspace='workspace-write',network=False))
        if project else {})
    configuration=dict(directory_inputs=directory_inputs,**(dict(probe_protocol=True) if probe_protocol else {}))
    experiment_mode='external'
    if extract_probe_support is not None:
        configuration['extract_probe_support']=extract_probe_support
        experiment_mode='local'
        options['execution_config']=dict(executor='directory_fixture:command',configuration=configuration)
    launcher=tmp_path/'codex'
    if project:
        launcher.write_text('# synthetic declared launcher; never executed\n')
        launcher.chmod(0o700)
    controller.prepare(root,objective,public,[str(launcher)] if project else ['never-launched'],max_tokens=10000,max_seconds=120,
        max_steps=10,model='no-model',reasoning_effort='high',node_budget_mode='soft',
        experiment_mode=experiment_mode,delivery_review_policy=delivery_review_policy,**options)
    finish(root,1,'H',[],action='experiment',search_choice=dict(scope='Two explicit synthetic directory mechanisms',
        commitments=[dict(label=label,minimal_test='Observe the exact captured code',existing_ref=None)
            for label in ('P','Q')],
        focus=dict(index=None,action='screen')))
    job=c.build_job(root,2,'W',[1]);record=execution.record(root,2)
    anchor=budget.accept_node(root,job)
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs/002.json'),
        **(dict(budget_slice=anchor) if anchor is not None else dict(search_slice=search.accept(root,job)))))
    accepted_budget.accept_native(root,2,record,c.read(record/'native-intent.json'))
    work=c.workspace(root,2);config_path=work/'work/experiment-config.json'
    config=e.configure(root,2,'directory_fixture:command',configuration,config_path,
        worker_options=worker_options)
    research_file(config_path, 2)
    code=work/('project/src' if project else 'code');code.mkdir(parents=True,exist_ok=True)
    (code/'main.py').write_bytes(b'from helper import VALUE\nprint(VALUE)\n')
    (code/'helper.py').write_bytes(b'VALUE = "captured sibling"\n')
    return root,job,work,code,config,config_path


def _public_capability(item):
    class Declaration:
        def capabilities(self):return (item,)
    return e._public_capabilities(Declaration())[0]


def test_directory_capability_requires_exact_live_and_frozen_contract():
    capability=experiment_client.frozen_code_directory_capability()
    frozen=dict(public_capabilities=[_public_capability(capability)])
    assert experiment_client.supports_frozen_code_directory(frozen)
    assert not experiment_client.supports_frozen_code_directory({})
    assert experiment_client.frozen_code_directory_capability() in local_experiments.LocalExecution.capabilities()
    # Same-sized bytes and JSON's bool/int equality cannot amend the contract.
    with pytest.raises(e.IntegrityError,match='code directory capability'):
        _public_capability(replace(capability,content=capability.content.replace(b'directory',b'DIRECTORY')))
    with pytest.raises(e.IntegrityError,match='code directory capability'):
        _public_capability(replace(capability,public_summary=dict(capability.public_summary,version=True)))
    for changed in (dict(frozen['public_capabilities'][0],payload_schema_version=True),
            dict(frozen['public_capabilities'][0],public_summary=dict(capability.public_summary,version=True))):
        with pytest.raises(e.IntegrityError,match='Frozen code directory capability'):
            experiment_client.supports_frozen_code_directory(dict(public_capabilities=[changed]))
    with pytest.raises(e.IntegrityError,match='Frozen code directory capability'):
        experiment_client.supports_frozen_code_directory(dict(public_capabilities=frozen['public_capabilities']*2))


@pytest.mark.process_e2e
@pytest.mark.parametrize('project',[False,True])
def test_declared_provider_receives_frozen_directory_and_query_survives_export_removal(
        tmp_path,monkeypatch,capsys,directory_registry,project):
    root,job,work,code,config,config_path=_case(tmp_path,project=project)
    (work/'work/unselected.py').write_bytes(b'not part of code\n')
    helper=(code/'helper.py').read_bytes()

    def edit_draft(payload):
        (code/'helper.py').write_bytes(b'VALUE = "later mutable draft"\n')
        assert Path(payload.local_path).with_name('helper.py').read_bytes()==helper

    directory_registry['before_prepare']=edit_draft
    result=e.dispatch(config,code/'main.py',new=True,mechanism=c.read(config_path.with_name('research.json')))
    assert result['status']=='known_success'
    call=result['call_id'];accepted=e.Records(config).accepted(call);version=accepted['code_version']
    assert set(version)=={'version','object_format','commit','tree_path','selection','entry','logical_root'}
    assert version['selection']=='directory'
    assert version['logical_root']==('project' if project else 'code')
    assert version['entry']==('src/main.py' if project else 'main.py')
    assert accepted['source_script']==str(code/'main.py')
    assert not (e.Records(config).directory(call)/'source.py').exists()
    assert directory_registry['submitted']==[dict(prepared=accepted['prepared'],code_version=version,
        entry=(code/'main.py').read_bytes(),helper=helper)]
    exported=Path(accepted['prepared']['local_path'])
    assert exported!=code/'main.py'
    assert exported.with_name('helper.py').read_bytes()==helper
    assert set(code_versions.verify(root,step=2,call_id=call,code_version=version))=={
        version['entry'],'src/helper.py' if project else 'helper.py'}
    imported=subprocess.run([sys.executable,'-B',str(exported)],cwd=tmp_path,
        capture_output=True,text=True,check=True,timeout=5)
    assert imported.stdout=='captured sibling\n'
    assert (code/'helper.py').read_bytes()!=helper
    assert e._code_version_binding(config,accepted)==root
    undeclared=dict(config,execution_interface={key:value for key,value in config['execution_interface'].items()
        if key!='public_capabilities'})
    with pytest.raises(e.IntegrityError,match='selected logical source'):
        e._code_version_binding(undeclared,accepted)
    code_versions.cleanup_export(root,step=2,call_id=call)
    assert not exported.exists()
    # Same-call CLI query must use retained controls, never recreate/consume code.
    monkeypatch.setattr(code_versions,'materialize',lambda *args,**kwargs:pytest.fail('query materialized code'))
    monkeypatch.setattr(code_versions,'verify',lambda *args,**kwargs:pytest.fail('query consumed code'))
    assert e.main(['--config',str(config_path),'query','--call-id',call])==0
    queried=json.loads(capsys.readouterr().out)
    assert queried['state']=='succeeded' and queried['call_id']==call
    assert len(directory_registry['submitted'])==1
    assert not exported.exists()


@pytest.mark.process_e2e
def test_undeclared_provider_keeps_file_selection_and_cannot_admit_project_directory(tmp_path,directory_registry):
    ordinary=tmp_path/'ordinary';ordinary.mkdir()
    root,job,work,code,config,config_path=_case(ordinary,directory_inputs=False)
    selection=experiment_client.code_selection(config,code/'main.py')
    assert selection['selection']=='file' and selection['code_root']==code
    result=e.dispatch(config,code/'main.py',new=True,mechanism=c.read(config_path.with_name('research.json')))
    assert result['status']=='known_success'
    accepted=e.Records(config).accepted(result['call_id'])
    assert accepted['code_version']['selection']=='file'
    assert not Path(accepted['prepared']['local_path']).with_name('helper.py').exists()
    code_versions.cleanup_export(root,step=2,call_id=result['call_id'])
    project=tmp_path/'project';project.mkdir()
    _,_,_,project_code,project_config,project_config_path=_case(project,project=True,directory_inputs=False)
    prepared=len(directory_registry['prepared'])
    with pytest.raises(e.UnsupportedExecution,match='does not declare frozen code directory inputs'):
        e.dispatch(project_config,project_code/'main.py',new=True,mechanism=c.read(project_config_path.with_name('research.json')))
    assert len(directory_registry['prepared'])==prepared
    assert e.Records(project_config).calls()==[]


@pytest.mark.process_e2e
def test_directory_capability_preserves_code_boundary_and_local_runtime_semantics(tmp_path,directory_registry):
    root,job,work,code,config,_=_case(tmp_path)
    facts=experiment_client.load_client_facts(config)
    outside=work/'work/outside.py';outside.write_bytes(b'print("outside")\n')
    with pytest.raises(e.CallerError,match='declared code/'):
        experiment_client._observe_code_selection(config,outside,resolved=outside,
            experiment_directory=None,facts=facts)
    with pytest.raises(e.CallerError,match='runtime directory'):
        experiment_client._observe_code_selection(config,code/'main.py',resolved=code/'main.py',
            experiment_directory=work/'experiments/run',facts=facts)
    assert not (work/'experiments/run').exists()
    local=dict(config,execution_interface=dict(config['execution_interface'],executor='local_execution:command',
        public_capabilities=e._public_capabilities(local_experiments.LocalExecution)))
    ordinary=experiment_client._observe_code_selection(local,code/'main.py',resolved=code/'main.py',
        experiment_directory=None,facts=facts)
    assert ordinary==dict(code_root=code,entry='main.py',selection='directory',logical_root='code')
    selected=experiment_client._observe_code_selection(local,code/'main.py',resolved=code/'main.py',
        experiment_directory=work/'experiments/run',facts=facts)
    assert selected==dict(code_root=code,entry='main.py',selection='directory',logical_root='code')
    with pytest.raises(e.CallerError,match='runtime directory'):
        experiment_client._observe_code_selection(local,code/'main.py',resolved=code/'main.py',
            experiment_directory=work/'experiments/nested/run',facts=facts)
    bound=dict(path='code/input.dat',source=str(code/'input.dat'),size_bytes=1)
    bound_job=dict(job,direct_materials=[*job.get('direct_materials',[]),bound])
    bound_facts=dict(facts,job=bound_job)
    with pytest.raises(e.CallerError,match='overlaps a bound scientific input'):
        experiment_client._observe_code_selection(config,code/'main.py',resolved=code/'main.py',
            experiment_directory=None,facts=bound_facts)
    linked=code/'alias.py';linked.symlink_to(code/'main.py')
    with pytest.raises(e.IntegrityError,match='exact ordinary path'):
        experiment_client._observe_code_selection(config,linked,resolved=linked,
            experiment_directory=None,facts=facts)


@pytest.mark.process_e2e
@pytest.mark.parametrize('inline',[False,True])
def test_bridge_code_dir_freezes_only_selected_branch(tmp_path,monkeypatch,directory_registry,inline):
    root,job,work,code,config,config_path=_case(tmp_path)
    branch=code/'P';branch.mkdir()
    (branch/'main.py').write_bytes(b'from helper import VALUE\nprint(VALUE)\n')
    helper=b'VALUE = "selected branch"\n'
    (branch/'helper.py').write_bytes(helper)
    sibling=code/'Q';sibling.mkdir()
    # A full code/ capture would reject this sibling's unsupported link.
    (sibling/'unselected.py').symlink_to(code/'main.py')
    original_scan=code_versions._scan
    workspace_scans=[]

    def selected_scan(code_root,*args,**kwargs):
        if Path(code_root).is_relative_to(work):
            workspace_scans.append(code_root)
            assert code_root==branch
        return original_scan(code_root,*args,**kwargs)

    monkeypatch.setattr(code_versions,'_scan',selected_scan)
    directory_registry['before_prepare']=lambda payload:(branch/'helper.py').write_bytes(b'VALUE = "changed draft"\n')
    server=SimpleNamespace(config_path=config_path,client=c.read(config_path),configuration=config,
        work=work,record=execution.record(root,2),stop=threading.Event(),environment={},
        launch=lambda *args:pytest.fail('directory fixture launched a Local process'),
        diagnostic_clean=lambda value,limit:value if limit is None else value[:limit])
    selection=(['--code-dir=code/P','--script=code/P/main.py'] if inline else
        ['--code-dir','code/P','--script','code/P/main.py'])
    errors=[]
    with e.diagnostic_reporter(errors.append,clean=server.diagnostic_clean):
        response=bridge._execute(server,['run',*selection,'--new-plan','--research','work/research.json'])
    diagnostic=(f'{type(errors[0]).__name__}: {errors[0]}' if errors else json.dumps(response,sort_keys=True))
    assert response['code']==0 and response['result']['status']=='known_success',diagnostic
    assert workspace_scans
    call=response['result']['call_id'];accepted=e.Records(config).accepted(call)
    version=accepted['code_version']
    assert version['selection']=='directory' and version['logical_root']=='code/P' and version['entry']=='main.py'
    assert accepted['source_script']==str(branch/'main.py')
    assert directory_registry['submitted'][0]['helper']==helper
    assert set(code_versions.verify(root,step=2,call_id=call,code_version=version))=={'main.py','helper.py'}
    assert e._code_version_binding(config,accepted)==root
    for logical in ('code/Q','work/P','code/P/../Q'):
        changed=dict(accepted,code_version=dict(version,logical_root=logical))
        with pytest.raises(e.IntegrityError):e._code_version_binding(config,changed)
    code_versions.cleanup_export(root,step=2,call_id=call)
    e.verify_scientific_inputs(accepted,config=config)
    assert not Path(accepted['prepared']['local_path']).exists()


@pytest.mark.process_e2e
def test_code_dir_rejects_invalid_scopes_before_preparation(tmp_path,directory_registry):
    root,job,work,code,config,config_path=_case(tmp_path)
    branch=code/'P';branch.mkdir()
    (branch/'main.py').write_bytes(b'print("P")\n')
    alias=code/'alias';alias.symlink_to(branch,target_is_directory=True)
    facts=experiment_client.load_client_facts(config)
    for selected in (code,work/'work',code/'missing',alias):
        with pytest.raises(e.CallerError):
            experiment_client._observe_code_selection(config,branch/'main.py',resolved=branch/'main.py',
                experiment_directory=None,code_directory=selected,facts=facts)
    with pytest.raises(e.CallerError,match='containing --script'):
        e.dispatch(config,code/'main.py',new=True,code_directory=branch)
    unsupported=dict(config,execution_interface=dict(config['execution_interface'],public_capabilities=[]))
    with pytest.raises(e.UnsupportedExecution,match='required by --code-dir'):
        experiment_client._observe_code_selection(unsupported,branch/'main.py',resolved=branch/'main.py',
            experiment_directory=None,code_directory=branch,facts=facts)
    local=dict(config,execution_interface=dict(config['execution_interface'],executor='local_execution:command'))
    selected=experiment_client._observe_code_selection(local,branch/'main.py',resolved=branch/'main.py',
        experiment_directory=work/'experiments/runtime',code_directory=branch,facts=facts)
    assert selected==dict(code_root=branch,entry='main.py',selection='directory',logical_root='code/P')
    project_path=tmp_path/'project-case';project_path.mkdir()
    _,_,_,project_code,project_config,_=_case(project_path,project=True)
    with pytest.raises(e.CallerError,match='does not support project scopes'):
        experiment_client.code_selection(project_config,project_code/'main.py',code_directory=project_code)
    assert directory_registry['prepared']==[] and e.Records(config).calls()==[]


def test_run_help_documents_probe_defaults_and_execution_bounds():
    usage = ' '.join(e.cli_help('run')['usage'].split())
    assert 'Diagnostic-only run of a single --script' in usage
    assert 'Returns stdout/stderr only.' in usage
    assert 'Default 30s for W/E and A consultations; 60s for A delivery review.' in usage
    assert 'Override with --timeout-seconds N, bounded by executor max_seconds and the research deadline.' in usage
    assert 'A delivery review requires --candidate; extraction and consultation probes omit it.' in usage
    assert 'up to' not in usage


@pytest.mark.process_e2e
@pytest.mark.parametrize('seconds,expected',[(None,30),(120,120),(15,15)],ids=['default','override','historical'])
def test_worker_probe_freezes_one_file_and_does_not_admit_a_research_mechanism(
        tmp_path, capsys, directory_registry, seconds, expected):
    worker_options={}
    root, _, work, code, config, config_path = _case(tmp_path,probe_protocol=True,worker_options=worker_options)
    assert worker_options['debug_probe'] is True
    probe = code/'check.py'
    probe.write_text('print("transient diagnostic")\n')
    ordinary = ['--config', str(config_path), 'run', '--probe', '--script', str(probe)]
    for extra in (['--timeout-seconds', '0'], ['--timeout-seconds', '-1'], ['--timeout-seconds', '1.5'],
            ['--mechanism', 'w002.P'],
            ['--register', 'artifacts/model.py'], ['--code-dir', str(code)]):
        assert e.main([*ordinary, *extra]) == 2
        assert json.loads(capsys.readouterr().out)['status'] == 'caller_error'
    assert e.Records(config).calls() == []
    assert bridge._arguments(['run','--probe','--script','code/check.py'], work, config) == [
        'run','--probe','--script',str(probe)]
    timeout = [] if seconds is None else ['--timeout-seconds', str(seconds)]
    assert e.main([*ordinary, *timeout]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['debug_probe'] is True
    records = e.Records(config)
    call = receipt['call_id']
    accepted = records.accepted(call)
    assert accepted['debug_probe'] is True and accepted['timeout_seconds'] == expected
    assert 'mechanism_binding' not in accepted and 'result_declaration' not in accepted
    assert accepted['code_version']['selection'] == 'file'
    assert set(code_versions.verify(root, step=2, call_id=call,
        code_version=accepted['code_version'])) == {'check.py'}
    assert directory_registry['submitted'][0]['helper'] is None
    assert worker_research.investment(config['scope'], [accepted])['total_calls'] == 0
    with pytest.raises(e.CallerError, match='Debug probes retain logs only'):
        e.publish_registration(config, call_id=call, artifact='artifacts/model.py')
    assert e.main(['--config',str(config_path),'query','--call-id',call]) == 0
    queried = json.loads(capsys.readouterr().out)
    assert queried['call_id'] == call and queried['debug_probe'] is True
    assert len(directory_registry['submitted']) == 1
    directory = records.directory(call)
    observation = json.loads(e.read(directory/'execution-observation.json'))
    assert e.verify_observation(observation, lambda item: Path(item['path']),
        interface=config['execution_interface']) == 'known_success'
    originals = {directory/name: (directory/name).read_bytes() for name in (
        'accepted.json', 'completed.json', 'execution-observation.json')}
    assert e.main(['--config',str(config_path),'run','--script',str(code/'main.py'),
        '--new-plan','--research',str(work/'work/research.json'),'--register','artifacts/model.py']) == 0
    research = json.loads(capsys.readouterr().out)
    assert len(research['candidate_ids']) == 1
    finish(root,2,'W',[1],preserve_native_intent=True)
    seal = c.read(execution.record(root,2)/'result-identity.json')
    facts = c.read(root/seal['observations']['path'])
    assert [row['call_id'] for row in facts['managed_calls']] == [research['call_id']]
    assert call not in json.dumps(facts['execution_facts'])
    assert len(facts['candidates']) == 1
    c.validate(work)
    assert all(path.read_bytes() == data for path,data in originals.items())
    assert e.main(['--config',str(config_path),'query','--call-id',call]) == 0
    queried = json.loads(capsys.readouterr().out)
    assert queried['call_id'] == call and queried['debug_probe'] is True
    assert len(directory_registry['submitted']) == 2


def _review_probe_case(tmp_path,capsys,*,support=True,delivery_review_policy=None):
    root,_,work,code,_,config_path=_case(tmp_path,probe_protocol=True,delivery_review_policy=delivery_review_policy)
    assert e.main(['--config',str(config_path),'run','--script',str(code/'main.py'),
        '--new-plan','--research',str(work/'work/research.json'),'--register','artifacts/model.py'])==0
    receipt=json.loads(capsys.readouterr().out)
    finish(root,2,'W',[1],preserve_native_intent=True)
    job=c.build_job(root,3,'A',[1,2],evidence_return=dict(kind='delivery_review',step=2,corrections_used=0))
    work,config,config_path,options=_configure_review_probe(root,job,support=support)
    candidates=[accepted_prefix.candidate(root,accepted_prefix.for_job(job),identity,allow_short=False)['public_reference']
        for identity in receipt['candidate_ids']]
    return root,job,work,config,config_path,options,candidates


def _accept_native_task(root, job):
    step = job['step']
    record = execution.record(root, step)
    anchor=budget.accept_node(root,job)
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),budget_slice=anchor))
    accepted_budget.accept_native(root,step,record,c.read(record/'native-intent.json'))


def _configure_review_probe(root, job, *, support=True):
    _accept_native_task(root, job)
    step = job['step']
    work=c.workspace(root,step);code=work/'code';code.mkdir(exist_ok=True)
    (code/'check.py').write_text('print("transient diagnostic")\n')
    config_path=work/'work/experiment-config.json';options={}
    config=e.configure(root,step,'directory_fixture:command',dict(probe_protocol=True,review_probe_support=support),
        config_path,worker_options=options)
    return work,config,config_path,options


@pytest.mark.parametrize('probe_cap', [None, 2], ids=['default-unlimited', 'explicit-cap'])
def test_delivery_review_probe_quota_is_fresh_on_gate_closed_reassessment(
        tmp_path,monkeypatch,capsys,directory_registry,probe_cap):
    assert delivery_review.MAX_PROBE_CALLS is None
    if probe_cap is not None:
        monkeypatch.setattr(delivery_review, 'MAX_PROBE_CALLS', probe_cap)
    policy = dict(rework_enabled=True, worker_delivery_owner=False, min_rework_seconds=0,
        rework_fraction=0, max_resume_research=1)
    root,job,work,config,config_path,options,candidates = _review_probe_case(
        tmp_path,capsys,delivery_review_policy=policy)
    assert delivery_review.rework_reason(job) is None

    def check_quota(work, config, config_path, options):
        assert options['review_probe'] is True and config['review_probe_only'] is True
        deadline = e.review_status(config)['research_wall_deadline']
        command = ['--config', str(config_path), 'run', '--probe', '--script',
            str(work/'code/check.py'), '--candidate', candidates[0]]
        count = 7 if probe_cap is None else probe_cap
        for ordinal in range(1, count + 1):
            seconds = {1: 300, 2: 15}.get(ordinal)
            timeout = [] if seconds is None else ['--timeout-seconds', str(seconds)]
            assert e.main([*command, *timeout]) == 0
            call_id = json.loads(capsys.readouterr().out)['call_id']
            assert call_id.startswith(f'probe-{ordinal:04d}-')
            accepted = e.Records(config).accepted(call_id)
            assert accepted['scope'] == config['scope']
            assert accepted['timeout_seconds'] == (60 if seconds is None else seconds)
            assert accepted['execution_research_deadline'] == deadline
            assert deadline == e.review_status(config)['research_wall_deadline']
        if probe_cap is not None:
            assert e.main(command) != 0
            refused = json.loads(capsys.readouterr().out)
            assert refused['status'] == 'review_required' and refused['accepted'] is False
        assert len(e.Records(config).probe_calls()) == count

    check_quota(work, config, config_path, options)
    finish(root,3,'A',[1,2],action='resume_research',preserve_native_intent=True)
    finish(root,4,'W',[2,3],stage_intent='decision')
    reassessment = c.build_job(root,5,'A',[4],evidence_return=delivery_review.make('delivery_review',4,0))
    assert delivery_review.rework_reason(reassessment) == 'delivery_review_rework_limit'
    check_quota(*_configure_review_probe(root, reassessment))


@pytest.mark.parametrize('support',[True,False])
@pytest.mark.parametrize('role',['E','A'])
def test_extraction_probe_cli_has_its_own_timeout_and_admission(tmp_path,monkeypatch,capsys,directory_registry,support,role):
    root,_,_,_,_,_ = _case(tmp_path,probe_protocol=True,extract_probe_support=support)
    finish(root,2,'W',[1],stage_intent='review' if role=='A' else 'extract',preserve_native_intent=True)
    job = c.build_job(root,3,role,[2],evidence_return=dict(role='W',step=2),
        **(dict(purpose='worker_consultation') if role=='A' else {}))
    _accept_native_task(root,job)
    work = c.workspace(root,3)
    script = work/'code/check.py'
    script.parent.mkdir(exist_ok=True)
    script.write_text('print("transient diagnostic")\n')
    config_path = work/'work/experiment-config.json'
    options = {}
    config = e.configure(root,3,'directory_fixture:command',
        dict(directory_inputs=True,probe_protocol=True,extract_probe_support=support),config_path,worker_options=options)
    if not support:
        assert config is None and 'extract_probe' not in options
        assert not config_path.exists()
        return
    assert config['extract_probe_only'] is True and options['extract_probe'] is True
    assert 'review_probe_only' not in config
    assert 'review_probe' not in options
    if role=='A':
        interface=dict(config['execution_interface'],extract_probe_only=True)
        prompt,instruction,_=native.render_scientific_request(job,{}, {},backend_name='codex',
            instruction_transport='developer',execution_interface=interface,managed_command=['exp'])
        assert prompts.load('runtime_protocol','extract_probe_help') in prompt+instruction
        binding,_=json.JSONDecoder().raw_decode(next(line.removeprefix('Execution: ') for line in prompt.splitlines()
            if line.startswith('Execution: ')))
        assert binding['extract_probe']['access']=='read-only'
        assert binding['extract_probe']['outputs']=='stdout/stderr only'
        assert 'review_probe' not in binding
    monkeypatch.chdir(work)
    base = ['--config',str(config_path)]
    command = ['run','--probe','--script','code/check.py']
    forbidden = [
        ['run','--script','code/check.py'],
        [*command,'--candidate','candidate'],
        [*command,'--candidate=candidate'],
        ['register','--call-id','probe-0001','--artifact','artifacts/model.py'],
        ['memo','--kind','finding','--text','not a probe'],
        ['note','--call-id','probe-0001','--note-id','x','--note-file','code/check.py'],
        ['fetch','--source','/root/data/original','--to','code/copied'],
    ]
    for arguments in forbidden:
        with pytest.raises(e.UnsupportedExecution):
            bridge._arguments(arguments,work,config)
        assert e.main([*base,*arguments]) == 2
        assert json.loads(capsys.readouterr().out)['status'] == 'unavailable'
    for timeout in ('0','-1','1.5'):
        assert e.main([*base,*command,'--timeout-seconds',timeout]) == 2
        refused = json.loads(capsys.readouterr().out)
        assert refused['status'] == 'caller_error' and refused['accepted'] is False
    assert not e.Records(config).calls()
    assert bridge._arguments(command,work,config)[-1] == str(script)

    for ordinal, seconds in enumerate((300, None, 60, 1, 45, 45, 45), 1):
        timeout = ['--timeout-seconds',str(seconds)] if seconds is not None else []
        assert e.main([*base,*command,*timeout]) == 0
        response = json.loads(capsys.readouterr().out)
        call = response['call_id']
        assert call.startswith(f'probe-{ordinal:04d}-')
        assert response['debug_probe'] is True
        e._validate_probe_result(c.read(e.Records(config).directory(call)/'completed.json'))
        accepted = e.Records(config).accepted(call)
        e.validate_probe_job_eligibility(job,accepted,config['scope'])
        if role=='A' and ordinal==1:
            for changed in (dict(accepted,extract_probe=False),dict(accepted,review_probe_candidate={}),
                    {key:value for key,value in accepted.items() if key!='extract_probe'}):
                with pytest.raises(ValueError,match='Invalid diagnostic probe original'):
                    e.validate_probe_job_eligibility(job,changed,config['scope'])
        assert accepted['debug_probe'] is True and accepted['extract_probe'] is True
        assert accepted['timeout_seconds'] == (30 if seconds is None else seconds)
        assert accepted['scope'] == config['scope']
        assert accepted['code_version']['selection'] == 'file'
        assert accepted['execution_research_deadline'] == e.review_status(config)['research_wall_deadline']
        assert {'review_probe_candidate','mechanism_binding','result_declaration'}.isdisjoint(accepted)
    assert len(directory_registry['submitted']) == 7
    assert len(e.Records(config).probe_calls()) == 7
    assert e.main([*base,'query','--call-id',call]) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == call


@pytest.mark.parametrize('changes',[
    dict(purpose='formal_review'),dict(purpose='closeout'),dict(purpose='final_only'),
    dict(purpose=None),dict(purpose='consultation'),dict(formal_review={'path':'review.json'}),
    dict(final_only=True),dict(final_report={'source_cutoff':2}),dict(project={}),
    *({key:True} for key in ('engineering_repair','author_correction','correction_request',
        'delivery_correction','output_repair','author_closeout','work_repair')),
])
def test_a_probe_eligibility_rejects_other_purposes_and_repair_modes(changes):
    job=dict(role='A',purpose='worker_consultation',evidence_return=dict(role='W',step=2))
    assert e._extract_probe_eligible({},job,{})
    assert not e._review_probe_eligible({},job,{})
    blocked=dict(job,**changes)
    assert not e._extract_probe_eligible({},blocked,{})
    assert not e._review_probe_eligible({},blocked,{})
    assert not native._extract_probe_intent(dict(blocked,experiment_mode='local'),{})
    with pytest.raises(ValueError,match='Invalid diagnostic probe original'):
        e.validate_probe_job_eligibility(blocked,dict(debug_probe=True,extract_probe=True),dict(role='A'))


def test_ordinary_a_without_delivery_review_receives_no_probe_client(tmp_path,directory_registry):
    root,_,_,_,_,_=_case(tmp_path,probe_protocol=True,extract_probe_support=True)
    finish(root,2,'W',[1],stage_intent='review',preserve_native_intent=True)
    job=c.build_job(root,3,'A',[2])
    _accept_native_task(root,job)
    path=c.workspace(root,3)/'work/experiment-config.json'
    options={}
    config=e.configure(root,3,'directory_fixture:command',
        dict(directory_inputs=True,probe_protocol=True,extract_probe_support=True),path,worker_options=options)
    assert config is None
    assert not path.exists()
    assert {'extract_probe','review_probe'}.isdisjoint(options)


def test_consultation_output_repair_retains_only_original_extract_probe_tool():
    job=dict(role='A',purpose='worker_consultation',experiment_mode='local')
    session=dict(thread_id='original-thread')
    tool=dict(server='scid_experiment',tool='exp',shell_tool='shell')
    exp_only={key:value for key,value in tool.items() if key!='shell_tool'}
    expected=dict(exp_only,extract_probe=True)
    outcome=dict(native_started=True,native_backend='codex',thread_id=session['thread_id'],
        managed_experiment_tool=expected)
    assert native._output_repair_tool(job,session,tool,outcome)==expected
    assert native._output_repair_tool(job,session,tool,dict(outcome,
        managed_experiment_tool=dict(exp_only,review_probe=True))) is None
    # Legacy identities are admitted only with the exact extraction-only argv.
    legacy=dict(outcome,managed_experiment_tool=exp_only)
    for mode in ('--extract-probe-only','--review-probe-only','--output-repair'):
        arguments=['--launcher','exp',mode]
        argv=['codex','-c','mcp_servers.scid_experiment={args='+json.dumps(arguments)+'}']
        retained=native._output_repair_tool(job,session,tool,legacy,legacy_argv=argv)
        assert retained==(expected if mode=='--extract-probe-only' else None)


@pytest.mark.process_e2e
def test_delivery_review_probe_bridge_binds_candidate_and_limits_original_calls(tmp_path,capsys,directory_registry):
    assert delivery_review.MAX_PROBE_CALLS is None
    root,_,work,config,config_path,options,candidates=_review_probe_case(tmp_path,capsys)
    assert options['review_probe'] is True and config['review_probe_only'] is True
    assert 'extract_probe_only' not in config and 'extract_probe' not in options
    candidate=candidates[0]
    direct=['--config',str(config_path),'run','--probe','--script',str(work/'code/check.py')]
    for flags in ([],['--candidate','W002-C001'],
            *(['--candidate',candidate,'--timeout-seconds',timeout] for timeout in ('0','-1','1.5'))):
        assert e.main([*direct,*flags])!=0
        capsys.readouterr()
        assert e.Records(config).calls()==[]
    command=['run','--probe','--script','code/check.py','--candidate',candidate]
    with bridge.serve(work/bridge.SUBMISSION_DIRECTORY,config_path,work,
            launch=lambda *args:pytest.fail('review probe used host Local execution')):
        for ordinal in range(7):
            seconds = {0: 300, 1: 15}.get(ordinal)
            timeout = [] if seconds is None else ['--timeout-seconds', str(seconds)]
            response=bridge.client(work/bridge.SUBMISSION_DIRECTORY,[*command,*timeout])
            assert response['code']==0,response
            call=response['result']['call_id']
            assert call.startswith(f'probe-{ordinal + 1:04d}-')
            assert response['result']['debug_probe'] is True
            assert 'review_probe_candidate' not in json.dumps(response)
            accepted=e.Records(config).accepted(call)
            with pytest.raises(ValueError,match='Invalid diagnostic probe original'):
                e.validate_probe_job_eligibility(c.read(root/'jobs/003.json'),
                    dict(accepted,extract_probe=True),config['scope'])
            assert accepted['scope']==config['scope']
            assert accepted['timeout_seconds']==(60 if seconds is None else seconds)
            binding=accepted['review_probe_candidate']
            assert binding['reference']==candidate and Path(binding['path']).is_absolute()
            assert binding['size_bytes']==Path(binding['path']).stat().st_size
            assert binding['sha256']==e._file_sha256(binding['path'])
            assert accepted['code_version']['selection']=='file'
            assert accepted['execution_research_deadline']==e.review_status(config)['research_wall_deadline']
            assert bridge.client(work/bridge.SUBMISSION_DIRECTORY,['query','--call-id',call])['code']==0
        assert len(e.Records(config).probe_calls())==7
        review_path=Path(config['admission']['directory'])/'review.json'
        c.write(review_path,dict(c.read(review_path),pending=True,reason='reserve_reached'))
        assert e.review_status(config)['reason']=='reserve_reached'
        refused=bridge.client(work/bridge.SUBMISSION_DIRECTORY,command)
        assert refused['code']!=0,refused
        assert refused['result']['status']=='budget_exhausted'
        assert refused['result']['accepted'] is False
        assert refused['result']['reason']=='shared_budget_exhausted'
        assert len(e.Records(config).calls())==7
    assert len(directory_registry['submitted'])==1  # The bridge runs in its own process.
    for arguments in (['run','--script','code/check.py'],['fetch','--source','/candidate','--to','artifacts/copied'],
            ['compile','--implementation','code/check.py','--scientific-files','missing.json','--output','artifacts/new']):
        with pytest.raises(e.UnsupportedExecution):bridge._arguments(arguments,work,config)
    with pytest.raises(e.UnsupportedExecution):e.dispatch(config,work/'code/check.py')
    with pytest.raises(e.UnsupportedExecution):e.dispatch_descriptor(config,None)
    assert e.main(['--config',str(config_path),'run','--probe','--script',str(work/'code/check.py'),
        '--candidate','W002-C001'])==2
    capsys.readouterr()
    assert len(e.Records(config).calls())==7


@pytest.mark.process_e2e
def test_delivery_review_probe_requires_adapter_capability_without_writing_config(tmp_path,capsys,directory_registry):
    root,job,work,config,config_path,options,_=_review_probe_case(tmp_path,capsys,support=False)
    assert config is None and 'review_probe' not in options
    assert not config_path.exists() and not (execution.record(root,3)/'experiment-config.json').exists()
    ordinary=dict(job,evidence_return=None,purpose='consultation')
    assert not e._review_probe_eligible({},ordinary,{})


def test_delivery_review_probe_rejects_a_candidate_without_sealed_material(tmp_path,monkeypatch):
    reference='W002-C001/artifacts/model.py'
    facts=dict(root=tmp_path,job=dict(history=dict(prefix=dict(version=1))))
    def unbound(root,prefix,identity,*,allow_short):
        assert identity==reference and allow_short is False
        return dict(public_reference=reference)
    monkeypatch.setattr(accepted_prefix,'candidate',unbound)
    with pytest.raises(e.CallerError,match='sealed material binding'):
        e._review_probe_candidate(facts,reference)
    with pytest.raises(e.CallerError,match='requires an exact full'):
        e._review_probe_candidate(facts,None)


def test_delivery_review_probe_pins_the_existing_short_remaining_cutoff(tmp_path,monkeypatch):
    stamp=budget.clock_stamp()
    monkeypatch.setattr(budget,'clock_stamp',lambda:stamp)
    cutoff=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+2)
    config=dict(review_probe_only=True,scope={},native_attempt={},
        admission=dict(version=e.ADMISSION_VERSION,mode='soft',directory=str(tmp_path),stage_anchor={}))
    c.write(tmp_path/'review.json',dict(scope={},native_attempt={},stage_anchor={},boot_id=stamp['boot_id'],
        deadline_boottime=cutoff['at_boottime'],valid_until_boottime=stamp['at_boottime']+10,
        pending=False,reason=None))
    review=e.review_status(config)
    assert review['research_wall_deadline']==cutoff
    assert e._execution_budget_deadline(config,review)==cutoff
    assert 'research_wall_deadline' not in e.review_status(dict(config,review_probe_only=False))


@pytest.mark.parametrize('options',[
    dict(parent='candidate'),dict(new=True),dict(change='changed'),dict(mechanism='w002.P'),
    dict(code_directory=Path('/code/P')),dict(command_options={'experiment_directory':'run'}),
    dict(command_options={'result_declaration':{}}),
    *[dict(command_options={'timeout_seconds':timeout}) for timeout in (True,False,0,-1,1.0,'1')],
])
def test_shared_probe_preparation_rejects_invalid_options_before_any_facts(options):
    # No records, task facts or adapter are available: these are caller errors
    # at the shared preparation entrance, before any effect can be reached.
    with pytest.raises(e.CallerError,match='--probe'):
        e._prepare_descriptor({},None,None,None,[],client_facts={},debug_probe=True,**options)


@pytest.mark.parametrize('change',[
    dict(purpose='delivery_correction'),
    dict(author_correction={'reason':'correction'}),dict(correction_request={'reason':'correction'}),
    dict(engineering_repair={'candidate_id':'x'}),dict(project={}),
])
def test_probe_eligibility_excludes_corrections_and_project_work(change):
    config=dict(worker_research_enabled=True)
    job=dict(role='W')
    assert e._probe_eligible(config,job,{})
    assert not e._probe_eligible(config,dict(job,**change),{})
    assert not e._probe_eligible(dict(config,host_execution_authority={}),job,{})
    assert not e._probe_eligible(config,job,dict(output_repair={'reason':'repair'}))


@pytest.mark.process_e2e
def test_probe_refuses_local_before_preparation(tmp_path,monkeypatch,directory_registry):
    _,job,_,code,config,_=_case(tmp_path)
    monkeypatch.setattr(e,'load',lambda config:object.__new__(local_experiments.LocalExecution))
    with pytest.raises(e.UnsupportedExecution,match='does not support --probe'):
        e._original_dispatch_state(config,None,debug_probe_job=job)
    assert directory_registry['prepared']==[] and e.Records(config).calls()==[]


@pytest.mark.process_e2e
def test_probe_refuses_delivery_correction_at_exact_active_admission(tmp_path,directory_registry):
    _,job,_,_,config,_=_case(tmp_path,probe_protocol=True)
    correction=dict(job,evidence_return=dict(kind='delivery_correction',step=1,corrections_used=1))
    correction.pop('purpose',None)
    with pytest.raises(e.UnsupportedExecution,match='ordinary active W research task'):
        e._original_dispatch_state(config,None,debug_probe_job=correction)
    assert directory_registry['prepared']==[] and e.Records(config).calls()==[]


@pytest.mark.process_e2e
def test_scoped_candidate_delivery_materializes_verified_code_after_export_cleanup(
        tmp_path,capsys,directory_registry):
    root,_,work,code,config,config_path=_case(tmp_path,probe_protocol=True)
    branch=code/'P';branch.mkdir()
    entry=b'from helper import VALUE\nprint(VALUE)\n'
    helper=b'VALUE = "selected candidate branch"\n'
    (branch/'main.py').write_bytes(entry)
    (branch/'helper.py').write_bytes(helper)
    sibling=code/'Q';sibling.mkdir()
    (sibling/'unselected.py').symlink_to(code/'main.py')
    assert e.main(['--config',str(config_path),'run','--code-dir',str(branch),
        '--script',str(branch/'main.py'),'--new-plan','--research',
        str(work/'work/research.json'),'--register','artifacts/model.py'])==0
    result=json.loads(capsys.readouterr().out)
    assert result['registration']['status']=='complete'
    assert len(result['candidate_ids'])==1
    call=result['call_id']
    accepted=e.Records(config).accepted(call)
    directory=e.Records(config).directory(call)
    observation=json.loads(e.read(directory/'execution-observation.json'))
    assert e.verify_observation(observation,lambda item:Path(item['path']),
        interface=config['execution_interface'])=='known_success'
    assert observation['source_code_version']==accepted['code_version']
    assert accepted['code_version']['logical_root']=='code/P'
    assert accepted['result_declaration']['candidates']==[dict(artifact='artifacts/model.py')]
    exported=Path(accepted['prepared']['local_path'])
    code_versions.cleanup_export(root,step=2,call_id=call)
    assert not exported.exists()
    (branch/'main.py').write_bytes(b'print("later draft")\n')
    (branch/'helper.py').write_bytes(b'VALUE = "later sibling"\n')
    selected=delivery._selected_code(root,observation,materialize=True)
    assert selected['call_id']==call and selected['code_version']==accepted['code_version']
    materialized=Path(selected['source']['path'])
    assert materialized.read_bytes()==entry
    assert materialized.with_name('helper.py').read_bytes()==helper
    assert set(code_versions.verify(root,step=2,call_id=call,
        code_version=selected['code_version']))=={'main.py','helper.py'}
    assert len(directory_registry['submitted'])==1
    code_versions.cleanup_export(root,step=2,call_id=call)


@pytest.mark.process_e2e
@pytest.mark.parametrize('surface',['probe_metadata','probe_result','probe_public','probe_collection','probe_timeout',
    'probe_engineering_check'])
def test_probe_rejects_adapter_scientific_outputs(tmp_path,capsys,directory_registry,surface):
    _,_,_,code,config,config_path=_case(tmp_path,probe_protocol=True)
    if surface=='probe_collection':directory_registry[surface]=True
    elif surface=='probe_timeout':directory_registry['probe_metadata']=dict(timeout_seconds=15.0)
    elif surface=='probe_engineering_check':
        directory_registry['probe_metadata']=dict(engineering_check={'version':1})
    elif surface=='probe_metadata':
        directory_registry[surface]=dict(result_declaration={'outputs':['artifacts/model.py']})
    elif surface=='probe_public':directory_registry[surface]=dict(candidate_ids=['fake-candidate'])
    else:
        directory_registry[surface]=dict(result=dict(status='available',metrics=[],
            outputs=[dict(path='artifacts/model.py')],candidates=[dict(artifact='artifacts/model.py')]))
    assert e.main(['--config',str(config_path),'run','--probe','--script',str(code/'main.py')])!=0
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='integrity_error'
    assert 'candidate_ids' not in result
    for call in e.Records(config).calls():
        assert not (call/'execution-observation.json').exists()


def test_pure_result_parser_reuses_decoded_value_and_exact_retained_names(monkeypatch):
    value=dict(version=1,metrics=[dict(name='score',value=2)],
        outputs=[dict(path='artifacts/model.py')],
        candidates=[dict(artifact='artifacts/model.py',metric='score')])
    monkeypatch.setattr(e,'read',lambda *args,**kwargs:pytest.fail('pure result parser read a file'))
    monkeypatch.setattr(local_experiments.json,'loads',lambda *args,**kwargs:pytest.fail('pure result parser decoded again'))
    result=local_experiments.LocalExecution.parse_result(value,[dict(name='model.py')])
    assert result==dict(status='available',metrics=value['metrics'],outputs=value['outputs'],candidates=value['candidates'])
    missing=local_experiments.LocalExecution.parse_result(value,[])
    assert missing['outputs']==[] and missing['candidates']==[]
    assert {row['code'] for row in missing['diagnostics']}=={
        'output_original_mapping_invalid','candidate_original_mapping_invalid'}
    invalid = local_experiments.LocalExecution.parse_result({},[])
    assert 'detail' in invalid
    assert {key: value for key, value in invalid.items() if key != 'detail'}==dict(
        status='invalid',metrics=[],outputs=[],diagnostic='result_json_invalid')


@pytest.mark.process_e2e
def test_probe_independent_numbering_handles_and_sealed_candidate_alignment(
        tmp_path, capsys, directory_registry):
    root, _, work, code, config, config_path = _case(tmp_path, probe_protocol=True)
    probe = code / 'check.py'
    probe.write_text('print("transient diagnostic")\n')
    probe_cmd = ['--config', str(config_path), 'run', '--probe', '--script', str(probe)]

    assert e.main(probe_cmd) == 0
    probe1 = json.loads(capsys.readouterr().out)
    assert probe1['call_id'].startswith('probe-0001-') and probe1['debug_probe'] is True

    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--research', str(work / 'work/research.json'), '--register', 'artifacts/model.py']) == 0
    sci1 = json.loads(capsys.readouterr().out)
    assert sci1['call_id'].startswith('0001-')
    assert sci1['candidate_ids'] == ['W002-C001/artifacts/model.py']
    mechanism_ref = e.Records(config).accepted(sci1['call_id'])['mechanism_binding']['mechanism_ref']

    assert e.main(probe_cmd) == 0
    probe2 = json.loads(capsys.readouterr().out)
    assert probe2['call_id'].startswith('probe-0002-') and probe2['debug_probe'] is True

    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--mechanism', mechanism_ref, '--register', 'artifacts/model.py']) == 0
    sci2 = json.loads(capsys.readouterr().out)
    assert sci2['call_id'].startswith('0002-')
    assert sci2['candidate_ids'] == ['W002-C002/artifacts/model.py']

    for handle, expected_id in (('P001', probe1['call_id']), ('P002', probe2['call_id']),
            ('C001', sci1['call_id']), ('C002', sci2['call_id'])):
        assert e.main(['--config', str(config_path), 'query', '--call-id', handle]) == 0
        assert json.loads(capsys.readouterr().out)['call_id'] == expected_id

    assert e.main(['--config', str(config_path), 'register', '--call-id', 'P001',
        '--artifact', 'artifacts/model.py']) == 2
    assert json.loads(capsys.readouterr().out)['status'] == 'caller_error'

    note_file = work / 'work/probe-note.txt'
    note_file.write_text('diagnostic note\n')
    assert e.main(['--config', str(config_path), 'note', '--call-id', 'P001',
        '--note-id', 'probe-note', '--note-file', str(note_file)]) == 2
    assert json.loads(capsys.readouterr().out)['status'] == 'caller_error'

    finish(root, 2, 'W', [1], preserve_native_intent=True)
    seal = c.read(execution.record(root, 2) / 'result-identity.json')
    facts = c.read(root / seal['observations']['path'])
    assert [row['call_id'] for row in facts['managed_calls']] == [sci1['call_id'], sci2['call_id']]
    assert probe1['call_id'] not in json.dumps(facts['managed_calls'])
    assert probe2['call_id'] not in json.dumps(facts['managed_calls'])
    record = history.rebuild(root, 3, write_cache=False)[-1]
    assert list(candidate_refs.references([record]).values()) == [
        'W002-C001/artifacts/model.py', 'W002-C002/artifacts/model.py']
    assert list(candidate_refs.references([record]).values()) == [
        sci1['candidate_ids'][0], sci2['candidate_ids'][0]]


@pytest.mark.process_e2e
def test_stopped_candidates_acquire_excludes_probes_and_aligns_scientific_ordinal(
        tmp_path, capsys, directory_registry):
    root, job, work, code, _, config_path = _case(tmp_path, probe_protocol=True)
    probe = code / 'check.py'
    probe.write_text('print("transient diagnostic")\n')
    probe_cmd = ['--config', str(config_path), 'run', '--probe', '--script', str(probe)]

    assert e.main(probe_cmd) == 0
    probe1 = json.loads(capsys.readouterr().out)
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--research', str(work / 'work/research.json'), '--register', 'artifacts/model.py']) == 0
    sci1 = json.loads(capsys.readouterr().out)
    assert e.main(probe_cmd) == 0
    probe2 = json.loads(capsys.readouterr().out)

    bundle = stopped_candidates.acquire(root, job, chain=execution.records(root, 2))
    assert [item['call_id'] for item in bundle['candidates']] == [sci1['call_id']]
    assert [item['reference'] for item in bundle['candidates']] == ['W002-C001/artifacts/model.py']
    assert list(bundle['candidate_references'].values()) == ['W002-C001/artifacts/model.py']
    assert probe1['call_id'] not in json.dumps(bundle)
    assert probe2['call_id'] not in json.dumps(bundle)


@pytest.mark.process_e2e
def test_observe_managed_calls_ignores_tampered_probes_and_refuses_explicit_selection(
        tmp_path, capsys, directory_registry):
    root, job, _, code, config, config_path = _case(tmp_path, probe_protocol=True)
    probe = code / 'check.py'
    probe.write_text('print("transient diagnostic")\n')
    assert e.main(['--config', str(config_path), 'run', '--probe', '--script', str(probe)]) == 0
    probe_call = json.loads(capsys.readouterr().out)['call_id']

    with pytest.raises(history.ObserverIntegrityError, match='Diagnostic probe cannot be selected'):
        history._observe_managed_calls(root, job, call_ids=[probe_call])

    accepted_path = e.Records(config).directory(probe_call) / 'accepted.json'
    original = c.read(c.regular(accepted_path))
    accepted_path.chmod(0o600)

    tampered_scope = dict(original, scope=dict(original['scope'], step=999))
    accepted_path.write_text(json.dumps(tampered_scope))
    assert history._observe_managed_calls(root, job) == []
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'

    tampered_binding = dict(original, mechanism_binding=dict(mechanism_ref='w002.bogus'))
    accepted_path.write_text(json.dumps(tampered_binding))
    assert history._observe_managed_calls(root, job) == []
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'

    accepted_path.unlink()
    assert history._observe_managed_calls(root, job) == []
    with pytest.raises(history.ObserverIntegrityError, match='Diagnostic probe cannot be selected'):
        history._observe_managed_calls(root, job, call_ids=[probe_call])


@pytest.mark.process_e2e
def test_delivery_review_probe_numbering_short_handle_and_clean_sealing(
        tmp_path, capsys, directory_registry):
    root, job, work, _, config_path, _, candidates = _review_probe_case(tmp_path, capsys)
    command = ['run', '--probe', '--script', 'code/check.py', '--candidate', candidates[0]]
    with bridge.serve(work / bridge.SUBMISSION_DIRECTORY, config_path, work,
            launch=lambda *args: pytest.fail('review probe used host Local execution')):
        response = bridge.client(work / bridge.SUBMISSION_DIRECTORY, command)
        assert response['code'] == 0, response
        probe_call = response['result']['call_id']
        assert probe_call.startswith('probe-0001-')
        queried = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'P001'])
        assert queried['code'] == 0 and queried['result']['call_id'] == probe_call
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == probe_call
    assert history._observe_managed_calls(root, job) == []
    finish(root, 3, 'A', [1, 2], preserve_native_intent=True)
    seal = c.read(execution.record(root, 3) / 'result-identity.json')
    facts = c.read(root / seal['observations']['path'])
    assert facts['managed_calls'] == []


@pytest.mark.process_e2e
def test_bridged_probe_collect_lookup_alias_and_resume_verification(
        tmp_path, directory_registry):
    collect_dir = tmp_path / 'collect'
    collect_dir.mkdir()
    _, _, work, code, _, config_path = _case(collect_dir, probe_protocol=True)
    (code / 'check.py').write_text('print("transient diagnostic")\n')
    with bridge.serve(work / bridge.SUBMISSION_DIRECTORY, config_path, work,
            launch=lambda *args: pytest.fail('probe used host Local execution')):
        run_res = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['run', '--probe', '--script', 'code/check.py'])
        assert run_res['code'] == 0, run_res
        probe_call = run_res['result']['call_id']
        assert probe_call.startswith('probe-0001-')
        collect_res = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['collect', '--call-id', 'P001'])
        assert collect_res['code'] == 0, collect_res
        assert collect_res['result']['status'] == 'collected'
        assert collect_res['result']['call_id'] == probe_call
        resumed = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['resume', '--submission-ref', collect_res['result']['submission_ref']])
        assert resumed['code'] == 0, resumed
        assert resumed['result']['status'] == 'collected'
        assert resumed['result']['call_id'] == probe_call

    lookup_dir = tmp_path / 'lookup'
    lookup_dir.mkdir()
    root, job, work2, code2, _, config_path2 = _case(lookup_dir, probe_protocol=True)
    (code2 / 'check.py').write_text('print("transient diagnostic")\n')
    directory_registry['probe_public'] = dict(candidate_ids=['fake-candidate'])
    with bridge.serve(work2 / bridge.SUBMISSION_DIRECTORY, config_path2, work2,
            launch=lambda *args: pytest.fail('probe used host Local execution')):
        bad_run = bridge.client(work2 / bridge.SUBMISSION_DIRECTORY, ['run', '--probe', '--script', 'code/check.py'])
        assert bad_run['code'] == 3 and bad_run['result']['status'] == 'integrity_error'
        bad_call = bad_run['result']['call_id']
        assert bad_call.startswith('probe-0001-')
        lookup_res = bridge.client(work2 / bridge.SUBMISSION_DIRECTORY, ['lookup', '--call-id', 'P001'])
        assert lookup_res['code'] == 3 and lookup_res['result']['status'] == 'integrity_error'
        assert lookup_res['result']['call_id'] == bad_call
        resumed_lookup = bridge.client(work2 / bridge.SUBMISSION_DIRECTORY,
            ['resume', '--submission-ref', lookup_res['result']['submission_ref']])
        assert resumed_lookup['code'] == 3 and resumed_lookup['result']['status'] == 'integrity_error'
        assert resumed_lookup['result']['call_id'] == bad_call
    assert bridge.terminal_caller_error(root, job, execution.record(root, 2)) is None


@pytest.mark.process_e2e
@pytest.mark.parametrize('damage', ['corrupt', 'missing', 'replaced-file', 'replaced-link'])
def test_damaged_probe_stays_outside_scientific_cli_bridge_seal_and_closeout(
        tmp_path, capsys, directory_registry, damage):
    root, job, work, code, config, config_path = _case(tmp_path, probe_protocol=True)
    (code / 'check.py').write_text('print("transient diagnostic")\n')
    with bridge.serve(work / bridge.SUBMISSION_DIRECTORY, config_path, work,
            launch=lambda *args: pytest.fail('directory fixture used host Local execution')):
        science1 = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--script', 'code/main.py', '--new-plan', '--research', 'work/research.json',
                '--register', 'artifacts/model.py'])
        assert science1['code'] == 0, science1
        sci1 = science1['result']
        assert sci1['candidate_ids'] == ['W002-C001/artifacts/model.py']
        mechanism_ref = e.Records(config).accepted(sci1['call_id'])['mechanism_binding']['mechanism_ref']
        probe = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--probe', '--script', 'code/check.py'])
        assert probe['code'] == 0, probe
        probe_call = probe['result']['call_id']
        assert probe_call.startswith('probe-0001-')
        accepted_probe = e.Records(config).directory(probe_call) / 'accepted.json'
        if damage == 'corrupt':
            accepted_probe.chmod(0o600)
            accepted_probe.write_bytes(b'{corrupt-json')
        elif damage == 'missing':
            accepted_probe.unlink()
        else:
            probe_directory = accepted_probe.parent
            moved_probe = tmp_path / 'moved-probe'
            probe_directory.rename(moved_probe)
            if damage == 'replaced-file':
                probe_directory.write_text('discarded diagnostic directory\n')
            else:
                probe_directory.symlink_to(moved_probe, target_is_directory=True)
        own_query = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'P001'])
        assert own_query['code'] == 3 and own_query['result']['status'] == 'integrity_error'
        if damage == 'replaced-link':
            query_row = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root)).get(
                2, own_query['result']['submission_ref'])
            assert query_row['state'] == 'integrity_error' and query_row['response_code'] == 3
            assert query_row['response']['status'] == 'integrity_error'
        probe_resume = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['resume', '--submission-ref', probe['result']['submission_ref']])
        assert probe_resume['code'] == 3 and probe_resume['result']['status'] == 'integrity_error'
        science_query = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'C001'])
        assert science_query['code'] == 0 and science_query['result']['call_id'] == sci1['call_id']
        science_run = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--script', 'code/main.py', '--new-plan', '--mechanism', mechanism_ref,
                '--register', 'artifacts/model.py'])
        assert science_run['code'] == 0, science_run
        sci2 = science_run['result']
        assert sci2['candidate_ids'] == ['W002-C002/artifacts/model.py']

    assert e.main(['--config', str(config_path), 'query', '--call-id', 'C001']) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == sci1['call_id']
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'
    note_file = work / 'work/probe-note.txt'
    note_file.write_text('diagnostic note\n')
    for arguments in (['note', '--call-id', 'P001', '--note-id', 'probe-note', '--note-file', str(note_file)],
            ['register', '--call-id', 'P001', '--artifact', 'artifacts/model.py']):
        assert e.main(['--config', str(config_path), *arguments]) == 2
        assert json.loads(capsys.readouterr().out)['status'] == 'caller_error'
    assert bridge.terminal_caller_error(root, job, execution.record(root, 2)) is None

    expected_calls = [sci1['call_id'], sci2['call_id']]
    bundle = stopped_candidates.acquire(root, job, chain=execution.records(root, 2))
    assert [row['call_id'] for row in bundle['candidates']] == expected_calls
    assert probe_call not in json.dumps(bundle)
    closeout = author_closeout.terminal_facts(root, 2)
    assert [row['call_id'] for row in closeout['calls']] == expected_calls
    call_refs = author_closeout._calls(root, 2)
    assert [row['path'] for row in call_refs] == sorted(row['path'] for row in call_refs)
    assert probe_call not in json.dumps(call_refs)

    finish(root, 2, 'W', [1], preserve_native_intent=True)
    seal = c.read(execution.record(root, 2) / 'result-identity.json')
    facts = c.read(root / seal['observations']['path'])
    assert [row['call_id'] for row in facts['managed_calls']] == expected_calls
    assert probe_call not in json.dumps(facts['managed_calls'])
    record = history.rebuild(root, 3, write_cache=False)[-1]
    assert list(candidate_refs.references([record]).values()) == [
        'W002-C001/artifacts/model.py', 'W002-C002/artifacts/model.py']


@pytest.mark.process_e2e
def test_failed_probe_resume_does_not_hide_later_scientific_caller_error(
        tmp_path, directory_registry):
    root, job, work, code, config, config_path = _case(tmp_path, probe_protocol=True)
    (code / 'check.py').write_text('print("transient diagnostic")\n')
    ordinary_arguments = ['run', '--script', 'code/not-created.py']
    with bridge.serve(work / bridge.SUBMISSION_DIRECTORY, config_path, work,
            launch=lambda *args: pytest.fail('probe used host Local execution')):
        science1 = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--script', 'code/main.py', '--new-plan', '--research', 'work/research.json',
                '--register', 'artifacts/model.py'])
        assert science1['code'] == 0, science1
        mechanism_ref = e.Records(config).accepted(
            science1['result']['call_id'])['mechanism_binding']['mechanism_ref']
        probe = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--probe', '--script', 'code/check.py'])
        assert probe['code'] == 0, probe
        accepted_probe = e.Records(config).directory(probe['result']['call_id']) / 'accepted.json'
        accepted_probe.chmod(0o600)
        accepted_probe.write_bytes(b'{corrupt-json')
        resumed = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['resume', '--submission-ref', probe['result']['submission_ref']])
        assert resumed['code'] == 3 and resumed['result']['status'] == 'integrity_error'
        assert bridge.terminal_caller_error(root, job, execution.record(root, 2)) is None
        science2 = bridge.client(work / bridge.SUBMISSION_DIRECTORY,
            ['run', '--script', 'code/main.py', '--new-plan', '--mechanism', mechanism_ref,
                '--register', 'artifacts/model.py'])
        assert science2['code'] == 0, science2
        assert science2['result']['candidate_ids'] == ['W002-C002/artifacts/model.py']
        ordinary_error = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ordinary_arguments)
        assert ordinary_error['code'] == 2 and ordinary_error['result']['status'] == 'caller_error'
    terminal = bridge.terminal_caller_error(root, job, execution.record(root, 2))
    assert terminal['arguments'] == ordinary_arguments


@pytest.mark.process_e2e
def test_bridged_and_direct_query_handle_corrupt_or_missing_sibling_accepted_json(
        tmp_path, capsys, directory_registry):
    root, job, work, code, config, config_path = _case(tmp_path, probe_protocol=True)
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--research', str(work / 'work/research.json'), '--register', 'artifacts/model.py']) == 0
    sci1 = json.loads(capsys.readouterr().out)
    mechanism_ref = e.Records(config).accepted(sci1['call_id'])['mechanism_binding']['mechanism_ref']
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--mechanism', mechanism_ref, '--register', 'artifacts/model.py']) == 0
    sci2 = json.loads(capsys.readouterr().out)

    accepted2 = e.Records(config).directory(sci2['call_id']) / 'accepted.json'
    original2 = c.read(c.regular(accepted2))
    accepted2.chmod(0o600)
    altered_documents = [dict(original2, call_id=sci1['call_id']),
        dict(original2, scope=dict(original2['scope'], step=999)),
        dict(original2, debug_probe=True), dict(original2, debug_probe=False), []]
    for damaged in [*(json.dumps(value).encode() for value in altered_documents),
            b'\xff', b'{corrupt-json']:
        accepted2.write_bytes(damaged)
        assert e.main(['--config', str(config_path), 'query', '--call-id', 'C002']) == 3
        assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'
        assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
            '--new-plan', '--mechanism', mechanism_ref]) == 3
        assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'
        assert len(e.Records(config).scientific_calls()) == 2
        with pytest.raises(ValueError):
            author_closeout.terminal_facts(root, 2)
    accepted2.write_bytes(b'{corrupt-json')
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'C001']) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == sci1['call_id']
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'C002']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'
    with pytest.raises(ValueError):
        history._observe_managed_calls(root, job)
    with pytest.raises(ValueError):
        stopped_candidates.acquire(root, job, chain=execution.records(root, 2))
    with pytest.raises(ValueError):
        author_closeout.terminal_facts(root, 2)

    with bridge.serve(work / bridge.SUBMISSION_DIRECTORY, config_path, work,
            launch=lambda *args: pytest.fail('query used host Local execution')):
        corrupt_res = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'C001'])
        assert corrupt_res['code'] == 0 and corrupt_res['result']['call_id'] == sci1['call_id']
        corrupt_own = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'C002'])
        assert corrupt_own['code'] == 3 and corrupt_own['result']['status'] == 'integrity_error'
        exact_res = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', sci1['call_id']])
        assert exact_res['code'] == 0 and exact_res['result']['call_id'] == sci1['call_id']

        accepted2.unlink()
        missing_res = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'C001'])
        assert missing_res['code'] == 0 and missing_res['result']['call_id'] == sci1['call_id']
        missing_own = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', 'C002'])
        assert missing_own['code'] == 3 and missing_own['result']['status'] == 'integrity_error'
        exact_res2 = bridge.client(work / bridge.SUBMISSION_DIRECTORY, ['query', '--call-id', sci1['call_id']])
        assert exact_res2['code'] == 0 and exact_res2['result']['call_id'] == sci1['call_id']
    with pytest.raises((OSError, ValueError)):
        history._observe_managed_calls(root, job)
    with pytest.raises((OSError, ValueError)):
        author_closeout.terminal_facts(root, 2)


@pytest.mark.process_e2e
def test_post_hoc_register_and_memo_align_with_scientific_handle_after_interleaved_probes(
        tmp_path, capsys, directory_registry):
    _, _, work, code, _, config_path = _case(tmp_path, probe_protocol=True)
    probe = code / 'check.py'
    probe.write_text('print("transient diagnostic")\n')
    probe_cmd = ['--config', str(config_path), 'run', '--probe', '--script', str(probe)]

    assert e.main(probe_cmd) == 0
    capsys.readouterr()
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--research', str(work / 'work/research.json')]) == 0
    sci1 = json.loads(capsys.readouterr().out)
    assert e.main(probe_cmd) == 0
    capsys.readouterr()

    assert e.main(['--config', str(config_path), 'register', '--call-id', 'C001',
        '--artifact', 'artifacts/model.py']) == 0
    registered = json.loads(capsys.readouterr().out)
    assert registered['status'] == 'registered'
    assert registered['call_id'] == sci1['call_id']
    assert registered['reference'] == 'W002-C001/artifacts/model.py'

    assert e.main(['--config', str(config_path), 'memo', '--kind', 'finding',
        '--text', 'Verified model artifact', '--ref', 'W002-C001/artifacts/model.py']) == 0
    memo = json.loads(capsys.readouterr().out)
    assert memo['status'] == 'memo_recorded'
    assert memo['refs'] == [f'work/retained-experiments/{sci1["call_id"]}/outputs/model.py']


@pytest.mark.process_e2e
def test_probe_negative_controls_reject_false_flag_and_ineligible_jobs(
        tmp_path, capsys, directory_registry):
    w_dir = tmp_path / 'w'
    w_dir.mkdir()
    root, job, _, code, config, config_path = _case(w_dir, probe_protocol=True)
    probe = code / 'check.py'
    probe.write_text('print("transient diagnostic")\n')
    assert e.main(['--config', str(config_path), 'run', '--probe', '--script', str(probe)]) == 0
    probe_call = json.loads(capsys.readouterr().out)['call_id']

    accepted_path = e.Records(config).directory(probe_call) / 'accepted.json'
    original = c.read(c.regular(accepted_path))
    accepted_path.chmod(0o600)
    accepted_path.write_text(json.dumps(dict(original, debug_probe=False)))
    with pytest.raises(e.IntegrityError):
        e.Records(config).accepted(probe_call)
    assert history._observe_managed_calls(root, job) == []
    assert stopped_candidates.acquire(root, job, chain=execution.records(root, 2))['items'] == []
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'

    accepted_path.write_text(json.dumps(original))
    correction_job = dict(job, evidence_return=dict(kind='delivery_correction', step=1, corrections_used=1))
    w_scope = protocol.stage_scope(root, job)
    assert history._observe_managed_calls_from_facts(root, correction_job,
        chain=execution.records(root, 2), scope=w_scope) == []
    job_path = root / 'jobs/002.json'
    job_path.chmod(0o600)
    c.write(job_path, c.job_record(correction_job))
    accepted_path.write_text(json.dumps(dict(original, scope=protocol.stage_scope(root, correction_job))))
    assert stopped_candidates.acquire(root, correction_job,
        chain=execution.records(root, 2))['items'] == []
    assert e.main(['--config', str(config_path), 'query', '--call-id', 'P001']) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'integrity_error'

    a_dir = tmp_path / 'a'
    a_dir.mkdir()
    aroot, ajob, awork, aconfig, aconfig_path, _, candidates = _review_probe_case(a_dir, capsys)
    command = ['run', '--probe', '--script', 'code/check.py', '--candidate', candidates[0]]
    with bridge.serve(awork / bridge.SUBMISSION_DIRECTORY, aconfig_path, awork,
            launch=lambda *args: pytest.fail('review probe used host Local execution')):
        response = bridge.client(awork / bridge.SUBMISSION_DIRECTORY, command)
        assert response['code'] == 0, response
        aprobe_call = response['result']['call_id']
    final_job = dict(ajob, final_report=dict(source_cutoff=2))
    assert history._observe_managed_calls_from_facts(aroot, final_job,
        chain=execution.records(aroot, 3), scope=protocol.stage_scope(aroot, ajob)) == []
    a_accepted_path = e.Records(aconfig).directory(aprobe_call) / 'accepted.json'
    a_original = c.read(c.regular(a_accepted_path))
    a_accepted_path.chmod(0o600)
    a_accepted_path.write_text(json.dumps(dict(a_original, debug_probe=False)))
    with pytest.raises(e.IntegrityError):
        e.Records(aconfig).accepted(aprobe_call)


@pytest.mark.process_e2e
def test_stopped_candidates_missing_accepted_preserves_subsequent_scientific_ordinal(
        tmp_path, capsys, directory_registry):
    root, job, work, code, config, config_path = _case(tmp_path, probe_protocol=True)
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--research', str(work / 'work/research.json'), '--register', 'artifacts/model.py']) == 0
    sci1 = json.loads(capsys.readouterr().out)
    mechanism_ref = e.Records(config).accepted(sci1['call_id'])['mechanism_binding']['mechanism_ref']
    assert e.main(['--config', str(config_path), 'run', '--script', str(code / 'main.py'),
        '--new-plan', '--mechanism', mechanism_ref, '--register', 'artifacts/model.py']) == 0
    sci2 = json.loads(capsys.readouterr().out)

    (e.Records(config).directory(sci1['call_id']) / 'accepted.json').unlink()
    bundle = stopped_candidates.acquire(root, job, chain=execution.records(root, 2))
    assert [item['call_id'] for item in bundle['candidates']] == [sci2['call_id']]
    assert [item['reference'] for item in bundle['candidates']] == ['W002-C002/artifacts/model.py']
    assert dict(call_id=sci1['call_id'], code='retained_call_original_missing') in bundle['candidate_diagnostics']
