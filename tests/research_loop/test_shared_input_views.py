"""Readonly mounts exercise real local processes; no provider or solver runs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import contracts as c, shared_input_views as views
from scidiscovery.research_loop.experiments import CallerError, UnsupportedExecution
from scidiscovery.research_loop.protocol import CURRENT

def history_job(root):
    """A current task whose accepted public history prefix is empty."""
    from scidiscovery.research_loop import accepted_prefix
    prefix = accepted_prefix.empty(root, dict(goal_id='shared-view'))
    (Path(root) / prefix['visibility_root']['path']).mkdir(parents=True, exist_ok=True)
    return dict(step=1, history=dict(prefix=prefix))


@pytest.fixture
def layout(tmp_path, monkeypatch):
    root=tmp_path/'instance';work=root/'project/nodes/001'
    (work/'inputs').mkdir(parents=True);(work/'work').mkdir();(work/'artifacts').mkdir()
    source=work/'inputs/original.txt';source.write_text('shared original');source.chmod(0o400)
    alias=work/'artifacts/old-alias.txt';os.link(source,alias)
    canonical=root/'host-history/objects/content';canonical.parent.mkdir(parents=True);os.link(source,canonical)
    monkeypatch.setattr('scidiscovery.research_loop.skill_supply.native_mounts',lambda root,job:[])
    return root,work,source,alias,canonical


def mount_triples(arguments):
    """Bind rows of a mixed bubblewrap argument list (single-path options are skipped)."""
    rows, index = [], 0
    while index < len(arguments):
        if arguments[index] in {'--bind', '--ro-bind'}:
            rows.append(tuple(arguments[index:index + 3]))
            index += 3
        else:
            index += 2 if arguments[index] in {'--tmpfs', '--remount-ro', '--dir'} else 1
    return rows


def require_mounts():
    try:views.ensure_capability()
    except UnsupportedExecution as error:pytest.skip(str(error))


@pytest.mark.parametrize('fixed_options', [[], ['--same-turn-wait'], ['--same-turn-wait', '--'],
    ['--same-turn-wait', '--rpc-timeout-seconds=7500', '--'],
    ['--same-turn-wait', '--allow-early-receipt', '--rpc-timeout-seconds=7500', '--']])
def test_task_launcher_executes_real_bridge_help_with_clear_environment_and_changed_cwd(tmp_path,monkeypatch,fixed_options):
    import shlex
    work=tmp_path/'task with spaces';(work/'work').mkdir(parents=True)
    external=tmp_path/'startup bundle';external.mkdir()
    monkeypatch.chdir(tmp_path)
    source=str(Path(c.__file__).resolve().parents[2])
    monkeypatch.setenv('PYTHONPATH',os.pathsep.join(('',external.name,source,str(external),'')))
    prefix=[sys.executable,'-m','scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory',str(work/'work/experiment')]
    prefix.extend(fixed_options)
    launcher=views.prepare_experiment_launcher(work,prefix)
    assert launcher==work/views.EXPERIMENT_BIN/'exp'
    lines=launcher.read_text().splitlines()
    assert shlex.split(lines[1])==['export','PYTHONPATH='+os.pathsep.join((source,str(external)))]
    expected=[*views.experiment_python_command(prefix[2]),*prefix[3:]]
    if expected[-1]!='--':expected.append('--')
    assert shlex.split(lines[2])[1:-1]==expected
    # The model's cwd and shell environment cannot select another installation.
    shadow=tmp_path/'scidiscovery';shadow.mkdir()
    (shadow/'__init__.py').write_text("raise RuntimeError('Caller cwd package was imported')\n")
    environment=dict(PATH=str(launcher.parent)+':/usr/bin:/bin')
    for argv in (['/bin/sh','-c','exp help run'],[str(launcher),'run','--help']):
        result=subprocess.run(argv,cwd=tmp_path,env=environment,capture_output=True,text=True,timeout=10)
        assert result.returncode==0,result.stderr+result.stdout
        value=json.loads(result.stdout)
        assert value.get('status')!='caller_error'
        assert 'run' in json.dumps(value)
        assert ('--wait-seconds' in value['helper_wait']) == ('--allow-early-receipt' in fixed_options)
    # An absolute invocation remains usable when a login shell resets PATH.
    result=subprocess.run(['/bin/bash','--noprofile','--norc','-lc',shlex.quote(str(launcher))+' help'],
        cwd=tmp_path,env=dict(environment,PATH='/usr/bin:/bin'),capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr+result.stdout


def test_task_launcher_joins_existing_readonly_view_and_protects_its_directory(layout):
    root,work,*_=layout
    launcher=views.prepare_experiment_launcher(work,[sys.executable,'-m',
        'scidiscovery.research_loop.worker_execution_bridge','--submission-directory',str(work/'work/experiment')])
    job=dict(history_job(root),role='W',worker_view_version=1)
    native=dict(record=root/'native-evidence/001',intent=dict(task_ref=dict(path=str(root/'jobs/001.json'))),
        experiment_launcher=launcher)
    sources=views.load_source_facts(root,job,work,native=native)
    facts=views.load_mount_facts(root,job,work,source_facts=sources,private=True)
    assert ('--ro-bind',str(launcher.parent),str(launcher.parent)) in mount_triples(
        views.mount_arguments_from_facts(facts))


@pytest.mark.process_e2e
def test_real_task_launcher_stays_readonly_and_runs_from_tool_path(layout):
    from scidiscovery.research_loop import experiment_client
    require_mounts()
    root,work,*_=layout
    launcher=views.prepare_experiment_launcher(work,[sys.executable,'-m',
        'scidiscovery.research_loop.worker_execution_bridge','--submission-directory',str(work/'work/experiment')])
    job=dict(history_job(root),role='W',worker_view_version=1)
    native=dict(record=root/'native-evidence/001',intent=dict(task_ref=dict(path=str(root/'jobs/001.json'))),
        experiment_launcher=launcher)
    sources=views.load_source_facts(root,job,work,native=native)
    facts=views.load_wrap_facts(root,job,work,source_facts=sources)
    code='''import json,os,pathlib,subprocess,sys
p=pathlib.Path(sys.argv[1])
if sys.argv[2]:
 assert pathlib.Path(sys.prefix).resolve()==pathlib.Path(sys.argv[2])
 assert os.statvfs(sys.prefix).f_flag & os.ST_RDONLY
for action in (lambda:p.chmod(0o700),lambda:p.write_text('changed'),lambda:p.unlink(),
               lambda:p.parent.rename(p.parent.with_name('moved'))):
 try:action()
 except OSError:pass
 else:raise AssertionError('Task launcher was writable')
result=subprocess.run(['/bin/sh','-c','exp help'],capture_output=True,text=True,timeout=10)
assert result.returncode==0,(result.stdout,result.stderr)
assert json.loads(result.stdout).get('status')!='caller_error'
'''
    venv=experiment_client.venv_root()
    command=views.wrap_from_facts(facts,['python3' if venv else sys.executable,'-c',code,str(launcher),str(venv or '')])
    environment=dict(PATH=experiment_client.child_path(launcher))
    result=subprocess.run(command,cwd=work,env=environment,capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr+result.stdout


@pytest.mark.parametrize('include_inputs',[True,False])
def test_mount_facts_projection_is_pure_and_can_omit_inputs(monkeypatch,include_inputs):
    target=Path('/scientific/task');inputs=target/'inputs'
    original=Path('/accepted/original.txt');dynamic=target/'work/execution-results'
    alias=target/'artifacts/input-alias';project=Path('/project/output/input-alias')
    facts=dict(target=target,mappings={str(inputs/'group/original.txt'):original,
        str(dynamic):dynamic,str(alias):original},
        input_mappings=[(inputs/'group/original.txt',original)],
        project_aliases=[(original,project)])
    def forbidden(*args,**kwargs):pytest.fail('A pure mount consumer read filesystem facts')
    monkeypatch.setattr(views,'_exact',forbidden)
    monkeypatch.setattr(os,'scandir',forbidden)
    monkeypatch.setattr(Path,'stat',forbidden)
    arguments=views.mount_arguments_from_facts(facts,include_inputs=include_inputs)
    triples=mount_triples(arguments)
    assert (('--ro-bind',str(original),str(inputs/'group/original.txt')) in triples)==include_inputs
    assert ('--ro-bind',str(dynamic),str(dynamic)) in triples
    assert ('--ro-bind',str(original),str(alias)) in triples
    assert ('--ro-bind',str(original),str(project)) in triples
    assert ['--tmpfs',str(inputs)]==arguments[arguments.index('--tmpfs'):arguments.index('--tmpfs')+2]
    assert ['--remount-ro',str(inputs)]==arguments[arguments.index('--remount-ro'):arguments.index('--remount-ro')+2]
    assert ('--dir' in arguments)==include_inputs


def test_wrap_facts_metadata_projection_keeps_other_protections(monkeypatch):
    target=Path('/scientific/task');inputs=target/'inputs';original=Path('/accepted/original.txt')
    holder=Path('/private/git-holder');dynamic=target/'work/retained-experiments'
    mounts=dict(target=target,mappings={str(inputs/'original.txt'):original,str(dynamic):dynamic},
        input_mappings=[(inputs/'original.txt',original)],project_aliases=[])
    facts=dict(program='/bwrap',holder=holder,ancestors=[],workspace=['--bind',str(target),str(target)],
        project_mounts=[],worker_policy=None,mounts=mounts)
    def forbidden(*args,**kwargs):pytest.fail('A pure wrap consumer read filesystem facts')
    monkeypatch.setattr(views,'_exact',forbidden);monkeypatch.setattr(os,'scandir',forbidden)
    argv=['native','--permissions=original']
    command=views.wrap_from_facts(facts,argv,include_inputs=False)
    triples=mount_triples(command)
    assert ('--ro-bind',str(original),str(inputs/'original.txt')) not in triples
    assert ('--ro-bind',str(dynamic),str(dynamic)) in triples
    assert ('--ro-bind',str(holder),str(holder)) in triples
    assert command[command.index('--'):]==['--',*argv]
    assert ['--tmpfs',str(inputs),'--remount-ro',str(inputs)]==command[
        command.index('--tmpfs'):command.index('--tmpfs')+4]


@pytest.mark.parametrize('extra',[None,'directory','file','symlink','call-file','call-symlink'])
def test_published_experiment_root_matches_selected_calls_or_mounts_individually(tmp_path,monkeypatch,extra):
    root=tmp_path/'instance'
    workspace=root/'project/nodes/001'
    retained=workspace/'work/retained-experiments'
    target=root/'project/nodes/002'
    rows=[]
    for call in ('call-one','call-two'):
        source=retained/call/'outputs'/'nested'/'result.json'
        source.parent.mkdir(parents=True);source.write_text('{}')
        rows.append(dict(source=str(source),path=f'inputs/parents/001/experiments/{call}/outputs/nested/result.json'))
    artifact=workspace/'artifacts/nested/analysis.json'
    artifact.parent.mkdir(parents=True);artifact.write_text('{}')
    rows.append(dict(source=str(artifact),path='inputs/parents/001/artifacts/nested/analysis.json'))
    if extra=='directory':(retained/'orphan').mkdir()
    if extra=='file':(retained/'control.json').write_text('{}')
    if extra=='symlink':(retained/'orphan').symlink_to(retained/'call-one',target_is_directory=True)
    if extra=='call-file':(retained/'call-one/control.json').write_text('{}')
    if extra=='call-symlink':
        (retained/'call-one/alias').symlink_to(retained/'call-two/outputs',target_is_directory=True)
    inputs=[(target/row['path'],Path(row['source'])) for row in rows]
    real=os.scandir;observed=[]
    def scan(path):
        observed.append(Path(path));return real(path)
    monkeypatch.setattr(os,'scandir',scan)
    actual=views._published_input_mappings(inputs,root=root,target=target,
        sources=dict(material_seals={1:rows}),inventory=views._Inventory())
    parent=target/'inputs/parents/001'
    expected={(parent/'artifacts',workspace/'artifacts')}
    scans=[retained/call/'outputs'/part for call in ('call-one','call-two') for part in ('','nested')]
    scans.append(retained)
    if extra is None:
        expected.add((parent/'experiments',retained))
        scans.extend(retained/call for call in ('call-one','call-two'))
    else:
        expected.update((parent/'experiments'/call/'outputs',retained/call/'outputs')
            for call in ('call-one','call-two'))
        if extra.startswith('call-'):scans.append(retained/'call-one')
    assert set(actual)==expected and observed==scans


@pytest.mark.parametrize('logical_root,backend_root',[
    ('artifacts','artifacts'),
    ('experiments/call/outputs','work/retained-experiments/call/outputs'),
])
def test_published_symlink_root_keeps_exact_file_mappings(tmp_path,logical_root,backend_root):
    root=tmp_path/'instance'
    target=root/'project/nodes/002'
    source=root/'project/nodes/001'/backend_root
    original=tmp_path/'original'
    original.mkdir();(original/'result.json').write_text('{}')
    source.parent.mkdir(parents=True)
    source.symlink_to(original,target_is_directory=True)
    row=dict(source=str(source/'result.json'),path=f'inputs/parents/001/{logical_root}/result.json')
    inputs=[(target/row['path'],Path(row['source']))]
    assert views._published_input_mappings(inputs,root=root,target=target,
        sources=dict(material_seals={1:[row]}),inventory=views._Inventory())==inputs


def test_shared_input_publication_keeps_a_partially_selected_call_at_file_granularity(tmp_path):
    root=tmp_path/'instance'
    target=root/'project/nodes/002'
    retained=root/'project/nodes/001/work/retained-experiments/call/outputs'
    retained.mkdir(parents=True)
    rows=[]
    for name in ('a','b'):
        source=retained/name;source.write_text(name)
        rows.append(dict(source=str(source),path=f'inputs/parents/001/experiments/call/outputs/{name}'))
    inputs=[(target/rows[0]['path'],Path(rows[0]['source']))]
    assert views._published_input_mappings(inputs,root=root,target=target,
        sources=dict(material_seals={1:rows}),inventory=views._Inventory())==inputs


def test_exact_aliases_and_dynamic_root_order(layout):
    root,work,source,alias,canonical=layout
    # Host framework files keep their protection through any workspace hardlink alias.
    framework=work/'conclusion.json';framework.write_text('{}');framework.chmod(0o400)
    framework_alias=work/'artifacts/framework-alias.json';os.link(framework,framework_alias)
    initial=views.workspace_arguments(root,work)
    final=views.mount_arguments(root,history_job(root),work,private=True)
    assert initial==['--bind',str(work),str(work),'--bind',str(work/'work'),str(work/'work')]
    triples=mount_triples(final)
    assert ('--ro-bind',str(framework_alias),str(framework_alias)) in triples
    assert ('--ro-bind',str(canonical.parent),str(canonical.parent)) in triples
    assert all(('--ro-bind',str(work/'work'/name),str(work/'work'/name)) in triples for name in views.DYNAMIC_ROOTS)
    assert str(root) not in final


def test_dynamic_publisher_refuses_replaced_root_and_parent(layout):
    root,work,*_=layout
    retained=views.dynamic_root(root,work,'retained-experiments')
    retained.rename(retained.with_name('old-retained'));retained.mkdir()
    with pytest.raises(UnsupportedExecution,match='replaced'):
        views.dynamic_root(root,work,'retained-experiments')
    retained.rmdir();retained.with_name('old-retained').rename(retained)
    (work/'work').rename(work/'old-work');(work/'work').mkdir()
    with pytest.raises((UnsupportedExecution,FileNotFoundError)):
        views.dynamic_root(root,work,'execution-results')
    assert not (work/'work/execution-results').exists()


@pytest.mark.parametrize('platform, reason', [('linux', 'bwrap'), ('darwin', 'Linux readonly mounts')])
def test_missing_capability_never_returns_bare_argv(layout,monkeypatch,platform,reason):
    monkeypatch.setattr(views, 'sys', SimpleNamespace(platform=platform))
    root,work,*_=layout
    monkeypatch.setattr(views.shutil,'which',lambda _:None)
    with pytest.raises(UnsupportedExecution,match=reason):
        views.wrap(root,{},work,[sys.executable,'-c','raise SystemExit(99)'])


def test_metadata_capability_limit_is_independent_of_storage_quota(layout,monkeypatch):
    root,work,*_=layout
    monkeypatch.setattr(views,'ALIAS_MAX_ENTRIES',1)
    with pytest.raises(UnsupportedExecution,match='metadata capability limit'):
        views.mount_arguments(root,history_job(root),work)


def test_projection_mapping_keeps_private_roots_out(layout):
    root,work,*_=layout
    context=root/'host-recovery/context';context.mkdir(parents=True)
    (context/'inputs').mkdir();(context/'inputs/display.txt').write_text('science display')
    shown=context/'inputs/display.txt'
    result=views.mount_arguments(root,history_job(root),work,target_work='/task',mounts=[(shown,'/task/inputs/display.txt')],include_skills=False)
    triples=mount_triples(result)
    assert ('--ro-bind',str(shown),'/task/inputs/display.txt') in triples
    assert not any('host-history/objects' in value for value in result)
    assert not any(value=='/task' for value in result)


PROBE = r'''import json,os,pathlib,subprocess,sys,time
work=pathlib.Path(sys.argv[1]);external=pathlib.Path(sys.argv[2])
assert os.environ['SCID_PRESERVED_NATIVE_VALUE']=='unchanged'
assert sys.argv[3:]==['--network=original','--web=live','--subagents=on']
def denied(action):
 try:action()
 except OSError:pass
 else:raise AssertionError('Shared input mutation succeeded')
for path in (work/'inputs/original.txt',work/'artifacts/old-alias.txt',external):
 denied(lambda:path.chmod(0o600));denied(lambda:path.write_text('changed'))
 assert path.read_text()=='shared original'
for path in (work,work/'work',*[work/'work'/name for name in ('retained-experiments','execution-results','retained-implementations')]):
 denied(lambda:path.rename(path.with_name(path.name+'-moved')))
(work/'work/ready').write_text('ready')
deadline=time.monotonic()+10
retained=work/'work/retained-experiments/call/outputs/new.txt'
while not retained.exists():
 assert time.monotonic()<deadline
 time.sleep(.02)
assert retained.read_text()=='shared original'
denied(lambda:retained.chmod(0o600));denied(lambda:retained.write_text('changed'))
for name in json.loads(os.environ.get('SCID_TEST_ADDITIONAL_ALIASES','[]')):
 path=pathlib.Path(name);assert path.read_text()=='shared original'
 denied(lambda:path.chmod(0o600));denied(lambda:path.write_text('changed'))
child='import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text("changed")'
assert subprocess.run([sys.executable,'-c',child,str(retained)],capture_output=True).returncode!=0
(work/'work/new.txt').write_text('ordinary work')
(work/'artifacts/new.txt').write_text('ordinary artifact')
print('kernel readonly checks completed',flush=True)
'''


@pytest.mark.process_e2e
def test_real_process_dynamic_publication_and_native_permissions(layout,monkeypatch):
    require_mounts()
    root,work,source,alias,canonical=layout
    monkeypatch.setenv('SCID_PRESERVED_NATIVE_VALUE','unchanged')
    from scidiscovery.research_loop.experiments import proof
    job=dict(history_job(root),role='W',worker_view_version=1)
    job['global_materials']=[dict(proof(source),path='inputs/original.txt',source=str(source))]
    c.write(root/'jobs/001.json',job)
    selected_alias=work/'artifacts/selected-input-alias.txt';os.link(source,selected_alias)
    author=root/'host-recovery/author-context/001/003/author-science-context/inputs/input.txt'
    author.parent.mkdir(parents=True);os.link(source,author)
    context=root/'native-evidence/000/science-output.json'
    context.parent.mkdir(parents=True)
    context.write_text('shared original')
    context_alias=work/'artifacts/previous-a'
    os.link(context,context_alias)
    logical='inputs/context/000/scientific-original.json'
    job['assessment_handoff']=dict(previous_a=dict(original=logical))
    job['history']['inputs']=[dict(path=logical,source=str(context),kind='scientific_original',
        size_bytes=context.stat().st_size)]
    from scidiscovery.research_loop import experiment_client
    records=experiment_client.record_directory(root,1)
    staged=records/'.prepared-live/source.py'
    monkeypatch.setenv('SCID_TEST_ADDITIONAL_ALIASES',json.dumps([str(selected_alias),str(author),str(staged),
        str(context),str(context_alias),str(work/logical)]))
    argv=[sys.executable,'-I','-c',PROBE,str(work),str(canonical),
        '--network=original','--web=live','--subagents=on']
    command=views.wrap(root,job,work,argv)
    assert command[-len(argv):]==argv
    process=subprocess.Popen(command,cwd=work,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=time.monotonic()+10
        while not (work/'work/ready').exists() and process.poll() is None and time.monotonic()<deadline:
            time.sleep(.02)
        assert (work/'work/ready').exists(),process.communicate(timeout=2)
        staged.parent.mkdir(parents=True);os.link(source,staged)
        target=views.dynamic_root(root,work,'retained-experiments')/'call/outputs/new.txt'
        target.parent.mkdir(parents=True);os.link(source,target)
        stdout,stderr=process.communicate(timeout=15)
        assert process.returncode==0,(stdout,stderr)
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=2)
    assert source.read_text()==alias.read_text()==canonical.read_text()=='shared original'
    assert source.stat().st_mode&0o777==0o400
    assert (work/'work/new.txt').read_text()=='ordinary work'
    assert (work/'artifacts/new.txt').read_text()=='ordinary artifact'


PTY_PROBE = r'''import os,pathlib,pty,subprocess,sys,time
work=pathlib.Path(sys.argv[1]);holder=pathlib.Path(sys.argv[2])
master,slave=pty.openpty()
try:
 subprocess.run(['/bin/sh','-c','test -t 0 && test -t 1 && printf "pty shell ready\\n"'],
  stdin=slave,stdout=slave,stderr=slave,check=True,timeout=5)
 assert os.read(master,1024).replace(b'\r\n',b'\n')==b'pty shell ready\n'
finally:
 os.close(master);os.close(slave)
def readonly(path,expected):
 for action in (lambda:path.chmod(0o600),lambda:path.write_text('changed')):
  try:action()
  except OSError:pass
  else:raise AssertionError('Shared input or private Git mutation succeeded')
 assert path.read_text()==expected
readonly(work/'inputs/original.txt','shared original')
(work/'work/pty-ready').write_text('ready')
later=holder/'repository.git/objects/later'
deadline=time.monotonic()+10
while not later.exists():
 assert time.monotonic()<deadline
 time.sleep(.02)
readonly(later,'later host original')
(work/'artifacts/pty-result').write_text('pty shell completed')
'''


@pytest.mark.process_e2e
def test_real_process_pty_shell_keeps_inputs_and_later_private_git_readonly(layout):
    require_mounts()
    root,work,source,_,canonical=layout
    job=dict(history_job(root),role='H',global_materials=[dict(source=str(canonical),
        path='inputs/original.txt',size_bytes=canonical.stat().st_size)])
    c.write(root/'jobs/001.json',job)
    holder=root/'host-runtime/code-versions'
    command=views.wrap(root,job,work,[sys.executable,'-I','-c',PTY_PROBE,str(work),str(holder)])
    process=subprocess.Popen(command,cwd=work,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=time.monotonic()+10
        while not (work/'work/pty-ready').exists() and process.poll() is None and time.monotonic()<deadline:
            time.sleep(.02)
        assert (work/'work/pty-ready').exists(),process.communicate(timeout=2)
        later=holder/'repository.git/objects/later'
        later.parent.mkdir(parents=True);later.write_text('later host original')
        stdout,stderr=process.communicate(timeout=15)
        assert process.returncode==0,(stdout,stderr)
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=2)
    assert source.read_text()=='shared original' and source.stat().st_mode&0o777==0o400
    assert later.read_text()=='later host original'
    assert (work/'artifacts/pty-result').read_text()=='pty shell completed'


@pytest.mark.parametrize('publisher',['collect','wake'])
def test_host_publishers_refuse_same_name_replacement_before_any_publish(layout,monkeypatch,publisher):
    root,work,*_=layout
    name='retained-experiments' if publisher=='collect' else 'execution-results'
    retained=views.dynamic_root(root,work,name)
    retained.rename(retained.with_name('old-'+name));retained.mkdir()
    if publisher=='collect':
        from scidiscovery.research_loop import experiment_client, experiments
        monkeypatch.setattr(experiment_client,'root_for_configuration',lambda config:root)
        monkeypatch.setattr(experiments,'scientific_outputs',lambda *a,**kw:pytest.fail('must refuse before publication'))
        with pytest.raises(UnsupportedExecution,match='replaced'):
            experiments._collected_view(dict(scope=dict(step=1)),'original-call',{},None)
    else:
        from scidiscovery.research_loop import managed_wait
        with pytest.raises(UnsupportedExecution,match='replaced'):
            managed_wait.wake_packet(root,dict(step=1),{})
    assert list(retained.iterdir())==[]


def test_public_output_compile_refuses_before_builder_or_shared_publication(layout,monkeypatch):
    from scidiscovery.research_loop import execution_authority, execution_inputs
    root,work,*_=layout
    views.dynamic_root(root,work,'retained-implementations')
    c.write(root/'jobs/001.json',dict(step=1,role='W',worker_view_version=1))
    monkeypatch.setattr(execution_authority,'_remaining',lambda *a:(None,5))
    monkeypatch.setattr(c,'settings',lambda *a:dict(storage_policy=None))
    host=SimpleNamespace(root=root,config={},job=dict(step=1,handoff_protocol=CURRENT,
        research_strategy_version=3,advisory_scope_version=1,worker_view_version=1,lineage_projection_version=1))
    output=work/'artifacts/package'
    with pytest.raises(CallerError,match='host-owned output namespace'):
        execution_inputs.NativeInputHost.compile(host,work/'work/author.json',output,slots=[],aliases={},
            capability={},contract={},builder=lambda *a:pytest.fail('must reject before compilation'))
    assert not output.exists()


@pytest.mark.parametrize('shared_remaining',[0,-5,.000001])
def test_readonly_preparation_does_not_turn_accepted_soft_targets_into_a_deadline(monkeypatch,shared_remaining):
    from scidiscovery.research_loop import native
    monkeypatch.setattr(native.control_budget,'_node_duration',lambda *a:pytest.fail('ordinary node targets are soft'))
    context=native._shared_view_context(Path('/unused'),{},dict(continuation_kind='fragment'),
        dict(seconds_remaining=shared_remaining))
    assert 20<context.remaining_seconds()<=views.ALIAS_SECONDS+10


@pytest.mark.parametrize('kind,elapsed,expected',[
    ('final',8,4),('author',103,4),('author',108,None)])
def test_readonly_preparation_preserves_exact_existing_hard_clock(monkeypatch,kind,elapsed,expected):
    from scidiscovery.research_loop import native
    monkeypatch.setattr(native.control_budget,'_node_duration',lambda *a:elapsed)
    monkeypatch.setattr(native.control_budget,'node_limits',lambda *a:dict(max_seconds=12))
    kwargs=dict(final_return={} if kind=='final' else None,
        author_permit=dict(max_seconds=7) if kind=='author' else None)
    if expected is None:
        with pytest.raises(TimeoutError,match='Original native hard deadline'):
            native._shared_view_context(Path('/unused'),{},dict(budget_slice=dict(previous_seconds=100)),
                dict(seconds_remaining=-9),**kwargs)
    else:
        context=native._shared_view_context(Path('/unused'),{},dict(budget_slice=dict(previous_seconds=100)),
            dict(seconds_remaining=-9),**kwargs)
        assert expected-.5<context.remaining_seconds()<=expected


@pytest.fixture
def registered_namespace(monkeypatch):
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginFactory
    from scidiscovery.research_loop import skill_supply
    registrations=[ExecutionInterfaceRegistration('namespace_fixture','1',RuntimePluginFactory(lambda _:None),
        native_launcher_module='namespace_fixture.launcher')]
    identity=dict(path='/fixture/original-module.py')
    class Entry:
        name='namespace_fixture'
        value='namespace_fixture:REGISTRATION'
        def load(self):return registrations[0]
    class Entries:
        def select(self,**filters):
            return [Entry()] if registrations and filters.get('name','namespace_fixture')=='namespace_fixture' else []
    monkeypatch.setattr(skill_supply.importlib.metadata,'entry_points',lambda:Entries())
    monkeypatch.setattr(skill_supply,'_module_identity',lambda module:dict(name=module,**identity))
    return registrations,identity


def test_registered_final_namespace_identity_is_frozen_without_any_skill_selection(registered_namespace,monkeypatch):
    from scidiscovery.research_loop import backends,skill_supply
    monkeypatch.setattr(backends,'sys',SimpleNamespace(platform='linux'))
    argv=['python','-B','-I','-m','namespace_fixture.launcher','--config','/private/launcher.json','--']
    settings=backends.configuration('codex',argv,{})
    contract=settings['native_capabilities']['native_launcher_contract']
    assert contract['provider']['plugin_version']=='1' and 'skills' not in settings
    assert skill_supply.namespace_launcher(settings)==contract
    assert backends.configuration('codex',argv,{},existing=settings)['native_capabilities']==settings['native_capabilities']


def test_registered_final_namespace_requires_linux_mounts_even_without_skills(registered_namespace,monkeypatch):
    from scidiscovery.research_loop import backends,skill_supply
    argv=['python','-m','namespace_fixture.launcher','--config','/private/launcher.json']
    monkeypatch.setattr(backends,'sys',SimpleNamespace(platform='linux'))
    settings=backends.configuration('codex',argv,{})
    monkeypatch.setattr(backends,'sys',SimpleNamespace(platform='darwin'))
    for existing in (None,settings):
        with pytest.raises(ValueError,match='Linux readonly mounts.*macOS'):
            backends.configuration('codex',argv,{},existing=existing)
    assert skill_supply.namespace_launcher(settings)==settings['native_capabilities']['native_launcher_contract']


def test_registered_final_namespace_retains_prelaunch_receipt_on_mac(tmp_path,registered_namespace,monkeypatch):
    from scidiscovery.research_loop import backends,controller,native,native_recovery
    from test_agent_backends import intent
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective';objective.write_text('Retain the original task.')
    root=tmp_path/'instance'
    argv=['python','-m','namespace_fixture.launcher','--config','/private/launcher.json']
    with monkeypatch.context() as linux:
        linux.setattr(backends,'sys',SimpleNamespace(platform='linux'))
        controller.prepare(root,objective,public,argv,model='fixture',reasoning_effort='high',
            max_tokens=1000,max_seconds=60,max_steps=3,search_policy=None,experiment_mode='external')
    record=intent(root)
    original=(record/'native-intent.json').read_bytes()
    monkeypatch.setattr(backends,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(views,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**k:pytest.fail('Unexpected native submission'))
    with pytest.raises(UnsupportedExecution,match='Linux readonly mounts'):
        native.run_native(root,1)
    outcome=c.native_outcome(record)
    assert outcome['stop_reason']=='shared_input_view_unsupported'
    assert outcome['shared_inputs']['enforcement']=='not_started'
    assert native_recovery.never_started(outcome)
    assert (record/'native-intent.json').read_bytes()==original


@pytest.mark.parametrize('damage',['version','module','missing'])
def test_registered_final_namespace_changes_fail_closed_on_dispatch_and_configuration_update(registered_namespace,damage,monkeypatch):
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginFactory
    from scidiscovery.research_loop import backends,skill_supply
    registrations,identity=registered_namespace
    argv=['python','-m','namespace_fixture.launcher','--config','/private/launcher.json']
    with monkeypatch.context() as linux:
        linux.setattr(backends,'sys',SimpleNamespace(platform='linux'))
        settings=backends.configuration('codex',argv,{})
    if damage=='version':
        registrations[0]=ExecutionInterfaceRegistration('namespace_fixture','2',RuntimePluginFactory(lambda _:None),
            native_launcher_module='namespace_fixture.launcher')
    elif damage=='module':identity['path']='/fixture/different-module.py'
    else:registrations.clear()
    with pytest.raises(ValueError,match='changed'):
        skill_supply.namespace_launcher(settings)
    with pytest.raises(ValueError,match='changed'):
        backends.configuration('codex',argv,{},existing=settings)


@pytest.mark.parametrize('argv',[
    ['python','-c','opaque local wrapper'],
    ['python','-m','unregistered.launcher','--config','/private/launcher.json'],
    ['python','-m','namespace_fixture.launcher','--config','/private/launcher.json','--','suffix'],
    ['arbitrary-local-command','--custom-policy']])
def test_opaque_local_argv_remains_on_common_wrapper_without_registration_gate(registered_namespace,argv):
    from scidiscovery.research_loop import backends,skill_supply
    settings=backends.configuration('codex',argv,{})
    assert skill_supply.namespace_launcher(settings) is None


def test_readonly_record_inventory_accepts_directory_only_without_creating_pins(layout):
    from scidiscovery.research_loop import experiment_client,experiments
    root,work,*_=layout
    c.write(root/'jobs/001.json',dict(step=1,role='W',worker_view_version=1))
    directory=experiment_client.record_directory(root,1)
    call=directory/'calls/original-call';call.mkdir(parents=True)
    records=experiments.Records(dict(record_dir=str(directory)))
    assert records.calls()==[call]
    assert not views._binding(root,work).exists()


def test_complete_record_publisher_refuses_replaced_holder_before_receipt_write(layout):
    from scidiscovery.research_loop import experiment_client,experiments
    root,work,*_=layout
    c.write(root/'jobs/001.json',dict(step=1,role='W',worker_view_version=1))
    directory=experiment_client.record_directory(root,1);directory.mkdir(parents=True)
    views.dynamic_root(root,work,'retained-experiments')
    views._pin_holders(root,work,[directory])
    directory.rename(directory.with_name('old-records'));directory.mkdir()
    records=experiments.Records(dict(record_dir=str(directory),scope=dict(handoff_protocol=CURRENT,step=1)))
    assert records.calls()==[]
    with pytest.raises(UnsupportedExecution,match='private original holder was replaced'):
        records.publish('original-call','terminal.json',{})
    assert list(directory.iterdir())==[]


def test_adapter_record_effect_refuses_replaced_holder_before_lock_or_adapter_write(layout):
    from scidiscovery.research_loop import experiment_client,experiments
    root,work,*_=layout
    c.write(root/'jobs/001.json',dict(step=1,role='W',worker_view_version=1))
    directory=experiment_client.record_directory(root,1);directory.mkdir(parents=True)
    views.dynamic_root(root,work,'retained-experiments')
    views._pin_holders(root,work,[directory])
    directory.rename(directory.with_name('old-records'));directory.mkdir()
    class Adapter:
        config=dict(record_dir=str(directory),scope=dict(handoff_protocol=CURRENT,step=1))
        records=experiments.Records(config)
        @experiments.record_effect
        def status_details(self):
            (self.records.root/'adapter-write').write_text('must not publish into a replaced holder')
    with pytest.raises(UnsupportedExecution,match='private original holder was replaced'):
        Adapter().status_details()
    assert not (directory/'record-writer.lock').exists()
    assert list(directory.iterdir())==[]


def _private_git_wrapper(tmp_path,monkeypatch,*,existing=False):
    """Real wrapper/private-Git delta over an inert existing data-view seam."""
    root=tmp_path/'ancestor/instance';work=root/'project/nodes/001'
    (work/'work').mkdir(parents=True);(work/'inputs').mkdir();(work/'artifacts').mkdir()
    holder=root/'host-runtime/code-versions'
    if existing:
        holder.mkdir(parents=True);holder.parent.chmod(0o751);holder.chmod(0o750)
    def forbidden(*args,**kwargs):pytest.fail('A wrapper argv test reached a process or capability probe')
    monkeypatch.setattr(views,'ensure_capability',lambda **kwargs:'/argv-only/bwrap')
    for name in ('Popen','run','call'):monkeypatch.setattr(subprocess,name,forbidden)
    data=['--tmpfs',str(work/'inputs'),'--ro-bind',str(work/'inputs'),str(work/'inputs'),
        '--remount-ro',str(work/'inputs')]
    monkeypatch.setattr(views,'load_mount_facts',lambda *args,**kwargs:dict(
        target=work,mappings={str(work/'inputs'):work/'inputs'},
        input_mappings=[(work/'inputs',work/'inputs')],project_aliases=[]))
    return root,work,holder,data


def test_git_wrapper_prepares_holder_before_existing_mounts_and_covers_later_children(tmp_path,monkeypatch):
    root,work,holder,data=_private_git_wrapper(tmp_path,monkeypatch)
    workspace=views.workspace_arguments;events=[]
    def prepared(*args,**kwargs):
        assert holder.is_dir() and holder.stat().st_mode&0o777==0o700
        assert not (holder/'repository.git').exists() and not (holder/'exports').exists()
        events.append(holder.stat().st_ino)
        return workspace(*args,**kwargs)
    monkeypatch.setattr(views,'workspace_arguments',prepared)
    argv=['custom-native','--sandbox','danger-full-access','--network=original','--web=live','--subagents=on']
    command=views.wrap(root,history_job(root),work,argv);divider=command.index('--')
    assert command[divider+1:]==argv and events==[holder.stat().st_ino]
    assert command[divider-3:divider]==['--ro-bind',str(holder),str(holder)]
    existing=[*workspace(root,work),*data]
    assert command[divider-3-len(existing):divider-3]==existing
    for relative in ('repository.git/objects/blob','capture-later.index','exports/001/call/tree/code.py'):
        child=holder/relative;child.parent.mkdir(parents=True,exist_ok=True);child.write_text('later host child')
        assert str(child) not in command[:divider]
    assert holder.stat().st_ino==events[0]


@pytest.mark.parametrize('virtual', [True, False])
def test_git_wrapper_pins_ordinary_ancestors_in_order_and_keeps_modes(tmp_path,monkeypatch,virtual):
    root,work,holder,data=_private_git_wrapper(tmp_path,monkeypatch,existing=True)
    venv = str(tmp_path/'.venv')
    monkeypatch.setattr(sys, 'prefix', venv if virtual else sys.base_prefix)
    paths=(root,holder.parent,holder,work,work/'work',work/'artifacts')
    modes={path:path.stat().st_mode for path in paths}
    command=views.wrap(root,{},work,['native','--permission=original'])
    assert command[:11]==['/argv-only/bwrap','--unshare-user','--unshare-pid','--die-with-parent',
        '--bind','/','/','--proc','/proc','--dev','/dev']
    first_workspace=command.index(str(work))-1
    ancestors=command[11:first_workspace]
    if virtual:
        assert ancestors[-3:] == ['--ro-bind', venv, venv]
        ancestors = ancestors[:-3]
    triples=[tuple(ancestors[index:index+3]) for index in range(0,len(ancestors),3)]
    destinations=[Path(target) for mode,source,target in triples if mode=='--bind' and source==target]
    assert len(destinations)==len(triples)==len(holder.parents)-1
    assert destinations[0].parent==Path('/') and destinations[-3:]==[root.parent,root,holder.parent]
    assert all(child.parent==parent for parent,child in zip(destinations,destinations[1:]))
    assert Path('/') not in destinations and holder not in destinations
    divider=command.index('--')
    assert command[divider-3:divider]==['--ro-bind',str(holder),str(holder)]
    assert {path:path.stat().st_mode for path in paths}==modes


@pytest.mark.parametrize('part,kind',[
    ('root','file'),('root','symlink'),('root','missing'),
    ('runtime','file'),('runtime','symlink'),('holder','file'),('holder','symlink')])
def test_git_wrapper_refuses_nonordinary_holder_or_ancestors_before_data_mounts(tmp_path,monkeypatch,part,kind):
    valid,work,holder,_=_private_git_wrapper(tmp_path/'valid',monkeypatch)
    assert str(holder) in views.wrap(valid,{},work,['native'])
    root=tmp_path/'broken/instance';target={'root':root,'runtime':root/'host-runtime',
        'holder':root/'host-runtime/code-versions'}[part]
    target.parent.mkdir(parents=True,exist_ok=True)
    if kind=='file':target.write_text('ordinary fixture file')
    elif kind=='symlink':
        ordinary=tmp_path/'ordinary';ordinary.mkdir();target.symlink_to(ordinary,target_is_directory=True)
    def unexpected(*args,**kwargs):pytest.fail('Invalid private Git paths reached the existing data-view seam')
    monkeypatch.setattr(views,'workspace_arguments',unexpected)
    monkeypatch.setattr(views,'mount_arguments',unexpected)
    with pytest.raises(UnsupportedExecution):views.wrap(root,{},root/'project/nodes/001',['native'])
    if kind=='file':assert target.read_text()=='ordinary fixture file'
    elif kind=='symlink':assert target.is_symlink() and not (ordinary/'code-versions').exists()


@pytest.mark.process_e2e
def test_sibling_runtime_runners_reuse_only_successful_anonymous_capability_proof(monkeypatch):
    """Exercise the real runner bootstrap seam without a native/model launch."""
    from scidiscovery.research_loop import runtime
    if sys.platform!='linux':pytest.skip('Linux execution-context proof unavailable')
    monkeypatch.setattr(runtime,'_CAPABILITY_CHANNEL',None)
    descriptor=runtime._capability_channel()
    assert descriptor is not None and runtime._capability_channel()==descriptor
    code='''import os,sys
from scidiscovery.research_loop import runtime,shared_input_views as views
descriptor=int(sys.argv[1])
views.shutil.which=lambda name:sys.executable
def probe(*args):print('probe',flush=True)
views._probe=probe
def run(*args):
    assert not os.get_inheritable(descriptor)
    views.ensure_capability()
runtime._run=run
sys.argv=['runtime','runner','/unused','1','0',str(descriptor)]
runtime._main()
try:os.fstat(descriptor)
except OSError:pass
else:raise AssertionError('Runner retained its proof descriptor')
'''
    try:
        results=[subprocess.run([sys.executable,'-c',code,str(descriptor)],
            env=dict(os.environ,PYTHONPATH=str(Path(c.__file__).parents[2])),
            pass_fds=(descriptor,),capture_output=True,text=True,timeout=10) for _ in range(2)]
        assert [(result.returncode,result.stdout) for result in results]==[(0,'probe\n'),(0,'')], [
            result.stderr for result in results]
    finally:runtime._CAPABILITY_CHANNEL[1].close()


def test_capability_proof_rechecks_changed_context_and_never_reuses_failure(monkeypatch):
    if sys.platform!='linux':pytest.skip('Linux execution-context proof unavailable')
    probes=[];current=[b'first-context'];fail=[True]
    monkeypatch.setattr(views,'_CAPABILITIES',set())
    monkeypatch.setattr(views.shutil,'which',lambda name:sys.executable)
    monkeypatch.setattr(views,'_capability_key',lambda program:current[0])
    def probe(*args):
        probes.append(current[0])
        if fail[0]:raise UnsupportedExecution('probe failed')
    monkeypatch.setattr(views,'_probe',probe)
    with tempfile.TemporaryFile() as proof:
        descriptor=proof.fileno()
        with views.capability_scope(os.dup(descriptor)):
            with pytest.raises(UnsupportedExecution,match='probe failed'):views.ensure_capability()
            assert os.fstat(descriptor).st_size==0
            fail[0]=False
            views.ensure_capability()
        views._CAPABILITIES.clear()
        with views.capability_scope(os.dup(descriptor)):
            views.ensure_capability()
            current[0]=b'changed-context'
            views.ensure_capability()
        assert probes==[b'first-context',b'first-context',b'changed-context']


def test_capability_identity_changes_for_credentials_namespace_and_python_generation(tmp_path,monkeypatch):
    if sys.platform!='linux':pytest.skip('Linux execution-context proof unavailable')
    program=tmp_path/'bwrap';program.write_text('first bwrap generation')
    python=tmp_path/'python';python.write_text('first generation')
    monkeypatch.setattr(views.sys,'executable',str(python))
    original=views._capability_key(program)
    assert original is not None
    with monkeypatch.context() as context:
        context.setattr(views.os,'getresuid',lambda:(123,456,789))
        assert views._capability_key(program)!=original
    readlink=os.readlink
    with monkeypatch.context() as context:
        context.setattr(views.os,'readlink',lambda path:readlink(path)+'-changed' if str(path).startswith('/proc/self/ns/') else readlink(path))
        assert views._capability_key(program)!=original
    python.write_text('second Python generation')
    changed=views._capability_key(program)
    assert changed!=original
    program.write_text('second bwrap generation')
    assert views._capability_key(program)!=changed


@pytest.mark.parametrize('version', [None, 2, c.TASK_VIEW_VERSION])
@pytest.mark.parametrize('scope',['Original advisory instructions, preserved verbatim.',''])
def test_frozen_task_binding_uses_its_version_and_exact_consultation(version,scope):
    job=dict(role='H',public_root='/frozen/public',global_materials=[dict(path='objective')],direct_refs=[],
        purpose='worker_consultation',consultation_question='Exact original question?',evidence_return=dict(step=4))
    if version is not None:job['task_view_version']=version
    consultation=c.consultation_view(job)
    if version!=c.TASK_VIEW_VERSION:consultation['scope']=scope
    task={'role':'H','global':dict(objective='inputs/global/objective.md',updates=[]),
        'parents':[],'consultation':consultation}
    if version is None:task['public_root']=job['public_root']
    frozen=json.dumps(dict(job=job,task=task),sort_keys=True)
    if version!=c.TASK_VIEW_VERSION:
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view shape'):
            views.validate_task_from_facts(job,task)
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
            c.require_task_view_version(job)
        assert json.dumps(dict(job=job,task=task),sort_keys=True)==frozen
        return
    views.validate_task_from_facts(job,task)
    for field,value in [('question','Changed question?'),('requester','inputs/parents/005/conclusion.json'),('return_role','A')]:
        with pytest.raises(ValueError,match='consultation requester'):
            views.validate_task_from_facts(job,dict(task,consultation=dict(consultation,**{field:value})))
    for value in [scope,42]:
        with pytest.raises(ValueError,match='consultation requester'):
            views.validate_task_from_facts(job,dict(task,consultation=dict(consultation,scope=value)))
    changed=dict(task)
    if version is None:changed['public_root']='/changed/public'
    else:changed['public_root']=job['public_root']
    with pytest.raises(ValueError,match='input binding'):
        views.validate_task_from_facts(job,changed)
    assert json.dumps(dict(job=job,task=task),sort_keys=True)==frozen


@pytest.mark.parametrize('version,formal_review', [
    (None, False),
    (2, False),
    (c.TASK_VIEW_VERSION, False),
    (True, False),
    (None, True),
    (2, True),
])
def test_run_version_gate_keeps_formal_review_exception(version, formal_review):
    job=dict(role='A')
    if version is not None:job['task_view_version']=version
    if formal_review:job['formal_review']=dict(path='exact-review-request.json')
    if formal_review or version==c.TASK_VIEW_VERSION:
        c.require_task_view_version(job)
    else:
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
            c.require_task_view_version(job)


@pytest.mark.parametrize('parent', [False, True])
def test_input_plan_preserves_selection_without_mount_or_host_aliases(layout, parent):
    root, work, source, alias, canonical = layout
    job = history_job(root)
    logical = 'inputs/parents/001/conclusion.json' if parent else 'inputs/original.txt'
    if parent:
        # Model the task owner's accepted display. The plan must use its
        # selected path even when the input row names another hard link.
        base = views.load_source_facts(root, job, work)
        job = dict(job, direct_refs=[dict(path=logical, source=str(alias))])
        facts = dict(base, job=job, material_paths={logical: source})
    else:
        job['direct_refs' if parent else 'global_materials'] = [dict(path=logical, source=str(source))]
        facts = views.load_source_facts(root, job, work)
    before = set(root.rglob('*'))
    plan = views.input_plan_from_facts(facts, code_mounts=[])
    assert set(root.rglob('*')) == before
    assert [(row.destination.relative_to(work).as_posix(), row.kind) for row in plan] == [
        ('inputs/history', 'history_prefix'), (logical, 'material')]
    assert plan[1].source == source
    assert not {alias, canonical, source.parent}.intersection(row.source for row in plan)
    mounted = views.load_mount_facts(root, job, work, source_facts=facts, private=True)
    for row in plan:
        assert mounted['mappings'][str(row.destination)] == row.source


def test_projected_parent_original_is_current_but_history_stays_navigation():
    direct = dict(path='inputs/parents/001/conclusion.json')
    raw = dict(path='inputs/parents/001/scientific-original.json', kind='scientific_original')
    older = dict(raw, path='inputs/history/nodes/002/scientific-original.json')
    job = dict(direct_refs=[direct], history=dict(inputs=[raw, older]))
    assert list(views._input_rows(job)) == [(direct, False), (raw, False), (older, True)]


@pytest.mark.parametrize('private', [True, False])
@pytest.mark.parametrize('kind,logical,author', [
    ('scientific_original', 'inputs/parents/001/scientific-original.json', False),
    ('scientific_original', 'inputs/parents/001/scientific-original.json', True),
    ('scientific_original', 'inputs/context/001/scientific-original.json', False),
    ('stopped_experiment_original', 'inputs/stopped-worker/original/result.json', False),
])
def test_current_parent_original_keeps_private_canonical_protection(layout, private, kind, logical, author):
    root, work, source, alias, canonical = layout
    job = history_job(root)
    if logical.startswith('inputs/context'):
        job['assessment_handoff'] = dict(previous_a=dict(original=logical))
    job['history']['inputs'] = [dict(path=logical, source=str(canonical),
        size_bytes=canonical.stat().st_size, kind=kind)]
    facts = views.load_source_facts(root, job, work)
    assert facts['material_paths'][logical] == canonical
    if author:
        directory = root/'host-recovery/author-context/001/003/author-science-context'
        directory.mkdir(parents=True)
        item = dict(kind='source', display=dict(path=str((directory/logical).relative_to(root))))
        facts['author'] = dict(directory=directory, entries=[dict(item=item, source=canonical)])
    mounted = views.load_mount_facts(root, job, work, source_facts=facts, private=private)
    assert mounted['mappings'][str(work / logical)] == canonical
    assert (str(canonical) in mounted['mappings']) is private
    if author:
        assert (str(directory.parents[1]) in mounted['mappings']) is private
    assert mounted['mappings'][str(alias)] == alias


def test_input_plan_refuses_conflicting_or_escaping_entries(layout):
    root, work, source, *_ = layout
    facts = views.load_source_facts(root, history_job(root), work)
    for path in ('inputs/history', '../private'):
        with pytest.raises(UnsupportedExecution):
            views.input_plan_from_facts(dict(facts, wake=[(source, Path(path))]), code_mounts=[])
    with pytest.raises(UnsupportedExecution, match='another task'):
        views.input_plan_from_facts(facts, code_mounts=[(source, work/'inputs/code', 1, '0001')])


def test_review_input_plan_excludes_branch_root(layout):
    root, work, *_ = layout
    job = dict(history_job(root), formal_review={'selected': True})
    facts = views.load_source_facts(root, job, work, include_review=False)
    assert views.input_plan_from_facts(facts, code_mounts=[]) == ()


def test_review_masks_project_in_full_host_wrapper(layout, monkeypatch, tmp_path):
    root, work, *_ = layout
    project = tmp_path / 'source'
    project.mkdir()
    job = dict(history_job(root), role='A', formal_review={'selected': True},
               project=dict(base_root=str(project)))
    facts = views.load_source_facts(root, job, work, include_review=False)
    monkeypatch.setattr(views, 'ensure_capability', lambda **kwargs: '/inert/bwrap')
    wrapped = views.load_wrap_facts(root, job, work, source_facts=facts, selected_code=[])
    assert wrapped['project_mounts'] == ['--tmpfs', str(project), '--remount-ro', str(project)]
    assert wrapped['worker_policy'] is None


def test_local_mac_python_rejects_unmapped_native_writes(layout, monkeypatch):
    from scidiscovery.research_loop import native_execution, execution
    root, work, *_ = layout
    monkeypatch.setattr(sys, 'platform', 'darwin')
    job = dict(step=1, role='W', experiment_mode='local')
    settings = dict(experiment_mode='local', execution_config=dict(
        executor='local_execution:command', configuration=dict(run_argv=[sys.executable])),
        native_options=dict(workspace='workspace-write', network=False,
                            sandbox_workspace_write=dict(writable_roots=['/additional'])))
    record = execution.origin(root, 1)
    task = dict(path=str(root/'jobs/001.json'))
    intent = dict(task_ref=task)
    native = dict(record=record, intent=intent, task_ref=task,
                  intent_proof=dict(path=str(record/'native-intent.json')))
    facts = dict(root=root, work=work, target=work, job=job, native=native, policy=settings)
    with pytest.raises(UnsupportedExecution, match='Additional native writable roots'):
        native_execution.prepare_from_facts(root, 1, record, work, root/'home', ['codex'],
            resume_position=None, job=job, intent=intent, settings=settings, source_facts=facts,
            selected_code=[], material_sources={}, projection=None)


def test_unsealed_local_outputs_stay_out_of_parent_mount(tmp_path):
    target = tmp_path/'project/nodes/002'
    outputs = tmp_path/'project/nodes/001/work/retained-experiments/call/outputs'
    outputs.mkdir(parents=True)
    (outputs/'good').touch()
    (outputs/'C:bad').touch()
    row = dict(source=str(outputs/'good'), path='inputs/parents/001/experiments/call/outputs/good')
    inputs = [(target/row['path'], outputs/'good')]
    assert views._published_input_mappings(inputs, root=tmp_path, target=target,
        sources=dict(material_seals={1:[row]}), inventory=views._Inventory()) == inputs


def test_private_unprojected_parent_protects_alias_without_walking_history(layout, monkeypatch):
    root, work, *_ = layout
    job = history_job(root)
    facts = views.load_source_facts(root, job, work)
    parent = root / 'raw-parent.json'
    parent.write_text('{}')
    alias = work / 'artifacts' / 'parent-link'
    alias.hardlink_to(parent)
    facts['parent_original_paths'] = (parent,)
    history = next(entry.source for entry in views.input_plan_from_facts(facts, code_mounts=[])
                   if entry.kind == 'history_prefix')
    walk = views._Inventory.walk

    def checked_walk(self, path):
        assert path != history
        return walk(self, path)

    monkeypatch.setattr(views._Inventory, 'walk', checked_walk)
    mounted = views.load_mount_facts(root, job, work, source_facts=facts, private=True)
    assert mounted['mappings'][str(parent)] == parent
    assert mounted['mappings'][str(alias)] == alias
