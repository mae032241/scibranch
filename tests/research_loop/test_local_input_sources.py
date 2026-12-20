"""Exact current-W Local code; two tiny processes, synthetic native identities."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import uuid

import pytest

from execution_fixtures import execution_registry
from scidiscovery.research_loop import (accepted_budget, contracts as c, controller, execution, execution_inputs as inputs,
    experiment_client, experiments as e, formal_review as review, history, native, originals, qualification as q)
from scidiscovery.research_loop.local_experiments import LocalExecution
from scidiscovery.research_loop import worker_execution_bridge as bridge
from test_history_handoff import finish
from test_nonlocal_execution_observation import research, research_path


@pytest.fixture
def local_scene(tmp_path, monkeypatch, execution_registry):
    public=tmp_path/'public';public.mkdir();goal=public/'objective.md';goal.write_text('Use the exact supplied experiment and report one revised result.')
    launcher=tmp_path/'codex';launcher.write_text('# Native identity fixture only; never executed\n');launcher.chmod(0o700)
    root=tmp_path/'instance'
    options=dict(run_argv=[sys.executable],max_seconds=5)
    controller.prepare(root,goal,public,[str(launcher)],max_tokens=4000,max_seconds=120,max_steps=5,
        model='fixture',reasoning_effort='high',search_policy=None,experiment_mode='local',node_budget_mode='soft',
        execution_config=dict(executor='local_execution:command',configuration=options),
        formal_review_policy={'version':1},source_restrictions=[dict(source=str(goal),restriction='clear')])
    original_seal=c.seal_result

    def seal(root,step):
        work=c.workspace(root,step);record=c.host_record(work)
        thread=str(uuid.uuid5(uuid.NAMESPACE_URL,'local-input-source-'+str(step)))
        home=tmp_path/'identity';session=home/'sessions'/(thread+'.jsonl');session.parent.mkdir(parents=True,exist_ok=True)
        session.write_text(json.dumps(dict(type='session_meta',payload=dict(id=thread,cwd=str(work))))+'\n')
        (record/'native.jsonl').write_text(json.dumps(dict(type='thread.started',thread_id=thread))+'\n')
        outcome=c.read(record/'native-outcome.json');outcome.update(thread_id=thread,
            native_identity=dict(participant_scope='codex_exec_single_agent_v1',home=str(home),path=str(session)))
        c.write(record/'native-outcome.json',outcome)
        return original_seal(root,step)

    monkeypatch.setattr(c,'seal_result',seal)
    code='print("42")\n'
    finish(root,1,'H',[],action='experiment',files={'base/run.py':code,'base/value.txt':'42'})
    job=c.build_job(root,2,'W',[1]);work=c.workspace(root,2);record=c.host_record(work)
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs/002.json')))
    accepted_budget.accept_native(root,2,record,c.read(record/'native-intent.json'))
    path=work/'work/experiment-config.json'
    config=e.configure(root,2,'local_execution:command',options,path)
    return root,job,config,path


def authored(root):
    work=c.workspace(root,2);directory=work/'experiments/revision'
    script=work/'code/revision/run.py';script.parent.mkdir(parents=True);script.write_text('print("43")\n')
    return directory,script


@pytest.mark.process_e2e
def test_local_source_contract_unknown_originals_and_unknown_execution_do_not_upgrade(local_scene,tmp_path,monkeypatch):
    root,job,config,path=local_scene
    directory,script=authored(root)
    monkeypatch.setattr(LocalExecution,'_execute',lambda *args:None)  # No process/terminal; acceptance only.
    result=e.dispatch(config,script,mechanism=research(root,'1'),command_options=dict(experiment_directory=str(directory)))
    assert result['status']=='unknown'
    accepted=e.Records(config).accepted(result['call_id'])
    assert inputs.validate_local_input_sources(root,job,accepted)==[]
    rows=history._observe_managed_calls_from_facts(root,job,chain=execution.records(root,job['step']),scope=config['scope'])
    coverage=history._accept_managed_input_coverage(root,job,rows)
    assert len(coverage)==1 and coverage[0]['complete'] is False
    assert inputs.validate_local_input_sources(root,job,{key:value for key,value in accepted.items() if key!='input_sources'}) is None
    missing=deepcopy(accepted);missing['interface']['public_capabilities']=[]
    with pytest.raises(q.IntegrityError,match='unique frozen source capability'):
        inputs.validate_local_input_sources(root,job,missing)
    outside=tmp_path/'external';outside.mkdir();source=outside/'run.py';source.write_text('print("external")\n')
    descriptor=e.LocalFileDescriptor(name='outside',local_path=str(source),size_bytes=source.stat().st_size,media_type='text/x-python')
    adapter=e.load(config,path=path);metadata=adapter.acceptance_metadata(descriptor,command_options=dict(experiment_directory=str(outside)))
    view=adapter.input_sources(descriptor,metadata)
    assert view['files']==[dict(name='run.py',origin=dict(kind='unknown'))]


def test_python_environment_grants_venv_and_uv_installation(tmp_path, monkeypatch):
    from scidiscovery.research_loop import mac_command
    venv = tmp_path / 'project/.venv'
    installation = tmp_path / '.mac/python'
    monkeypatch.setattr(sys, 'prefix', str(venv))
    monkeypatch.setattr(sys, 'base_prefix', str(installation / 'cpython-3.12.16-macos-aarch64-none'))
    assert mac_command.python_environment() == {venv, installation}
    monkeypatch.setattr(sys, 'base_prefix', '/usr/local')
    assert mac_command.python_environment() == {venv, Path('/usr/local').resolve()}


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin execution policy')
@pytest.mark.parametrize('bound_work', [False, True])
def test_mac_python_uses_frozen_code_and_call_output(local_scene, monkeypatch, bound_work):
    from scidiscovery.research_loop import mac_input_view, mac_command, shared_input_views as views
    from scidiscovery.research_loop.local_experiments import artifact_directory
    root, job, config, path = local_scene
    directory, script = authored(root)
    work = c.workspace(root, 2)
    facts = views.load_source_facts(root, job, work, policy=c.settings(root))
    facts['native']['experiment_launcher'] = views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(work / bridge.SUBMISSION_DIRECTORY), '--same-turn-wait', '--'])
    monkeypatch.setattr(LocalExecution, '_execute', lambda *args: None)
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write', web='disabled')):
        result = e.dispatch(config, script, mechanism=research(root, '1'),
                            command_options=dict(experiment_directory=str(directory)))
        accepted = e.Records(config).accepted(result['call_id'])
        original = script.read_bytes()
        script.write_text('raise RuntimeError("unaccepted draft")')
        output = artifact_directory(config, result['call_id'])
        output.mkdir(parents=True)
        body = {key: value for key, value in config.items() if key != 'execution_interface'}
        # Exercise the same per-material observation for two accepted snapshots.
        first = 'work/first.dat' if bound_work else 'first.dat'
        for name in (first, 'second.dat'):
            (directory/name).parent.mkdir(exist_ok=True)
            (directory/name).write_text(name)
            accepted['snapshot_files'].append(dict(e.proof(directory/name), name=name))
        original_read = c.read
        job_reads = []
        def read(path, *args, **kwargs):
            if path == root/'jobs/002.json':
                job_reads.append(path)
            return original_read(path, *args, **kwargs)
        monkeypatch.setattr(c, 'read', read)
        e.verify_scientific_inputs(accepted, config=config)
        assert len(job_reads) == 1
        job_reads.clear()
        command, cwd, finish_call = mac_command.local_python(body, accepted, accepted['command'], accepted['cwd'])
        try:
            assert len(job_reads) == 1
            assert command[:2] == ['/usr/bin/env', '-i'] and '/usr/bin/sandbox-exec' in command
            assert command[command.index('-B') - 1] == sys.executable
            assert Path(command[-1]).read_bytes() == original
            assert (Path(cwd) / 'artifacts').samefile(output)
            assert (Path(cwd)/'second.dat').samefile(directory/'second.dat')
            assert (Path(cwd) / '../../inputs/global/objective.md').is_file()
            slot = Path(cwd) / 'work'
            assert slot.is_dir() and (Path(cwd) / first).samefile(directory / first)
            params = {path: key for key, path in
                      (item[2:].split('=', 1) for item in command if item.startswith('-D'))}
            writes = [line for line in command[command.index('-p')+1].splitlines()
                      if line.startswith('(allow file-read* file-write*')]
            assert any(f'(subpath (param "{params.get(str(slot))}"))' in line for line in writes) is not bound_work
        finally:
            finish_call(0, True, True)
        assert not Path(cwd).exists() and output.is_dir()
    mac_input_view.retire(root, work)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='requires real Darwin Seatbelt')
def test_mac_python_bridge_executes_without_inheriting_host_access(local_scene, monkeypatch):
    import subprocess
    from scidiscovery.research_loop import mac_input_view, shared_input_views as views
    from scidiscovery.research_loop.local_experiments import artifact_directory
    root, job, config, path = local_scene
    work = c.workspace(root, 2)
    runtime, script = authored(root)
    sibling = root.parent / 'public/unbound.txt'
    sibling.write_text('unbound material')
    monkeypatch.setenv('SCID_FIXTURE_PRIVATE', 'must not reach the experiment')
    script.write_text('''import json, os, sys
from pathlib import Path
assert "SCID_FIXTURE_PRIVATE" not in os.environ
assert sys.prefix == sys.argv[2], (sys.prefix, sys.argv[2])
assert os.environ['XDG_RUNTIME_DIR'] == os.environ['TMPDIR'] == os.environ['HOME']
assert os.environ['PYTHONDONTWRITEBYTECODE'] == '1' and sys.dont_write_bytecode
assert Path(os.environ['XDG_RUNTIME_DIR']).stat().st_mode & 0o777 == 0o700
objective = Path("../../inputs/global/objective.md")
assert "supplied experiment" in objective.read_text()
for path in (sys.argv[1], sys.argv[3]):
    try:
        Path(path).read_bytes()
    except PermissionError:
        continue
    raise RuntimeError("unbound file readable")
Path("work/scratch").write_text("scratch")
assert Path("work/scratch").read_text() == "scratch"
try:
    objective.open("ab").close()
except PermissionError:
    pass
else:
    raise RuntimeError("input writable")
Path("artifacts/answer").write_text("42")
assert Path("artifacts/answer").stat().st_mode & 0o777 == 0o600
Path("artifacts/result.json").write_text(json.dumps(dict(version=1, metrics=[],
    outputs=[dict(path="artifacts/answer",label="answer")], candidates=[])))
''')
    facts = views.load_source_facts(root, job, work, policy=c.settings(root))
    directory = work / bridge.SUBMISSION_DIRECTORY
    launcher = views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(directory), '--same-turn-wait', '--'])
    facts['native']['experiment_launcher'] = launcher
    with mac_input_view.task_view(facts, code_mounts=[], options=dict(workspace='workspace-write', web='disabled')):
        with bridge.serve(directory, path, work, launch=bridge.mac_launcher('local_execution:command')):
            result = subprocess.run([launcher, 'run', '--script', 'code/revision/run.py',
                '--experiment-dir', 'experiments/revision', '--new-plan', '--research', research_path(root, '1'),
                '--', str(root/'settings.json'), sys.prefix, str(sibling)], cwd=work, timeout=30, capture_output=True, text=True)
            assert result.returncode == 0, (result.stdout, result.stderr)
            receipt = json.loads(result.stdout)
            assert receipt['status'] == 'known_success', receipt
            assert (artifact_directory(config, receipt['call_id']) / 'answer').read_text() == '42'
            assert not (runtime / 'work/scratch').exists()
    mac_input_view.retire(root, work)


@pytest.mark.parametrize('entry', [None, 'sub/main.py'])
def test_mac_retained_script_binds_only_original_call(tmp_path, entry):
    from scidiscovery.research_loop import mac_command
    config = dict(record_dir=str(tmp_path))
    call = '0001-' + 'a' * 32
    directory = tmp_path / 'calls' / call
    run = directory / 'inputs' if entry else tmp_path / 'work'
    script = run / entry if entry else directory / 'source.py'
    script.parent.mkdir(parents=True)
    script.touch()
    (run / 'artifacts').mkdir(parents=True)
    accepted = dict(call_id=call, script_index=1)
    if entry:
        accepted['entry'] = entry
    args = [sys.executable, str(script)]
    assert mac_command._retained_script(config, accepted, tmp_path/'work', args, str(run)) == (
        run, script, {run if entry else script}, run/'artifacts')
    with pytest.raises(e.IntegrityError):
        mac_command._retained_script(config, accepted, tmp_path/'work', [sys.executable, '/other'], str(run))


@pytest.mark.process_e2e
def test_mac_alternate_python_uses_selected_runtime(tmp_path):
    from scidiscovery.research_loop import mac_command, mac_input_view, python_environment
    interpreter = tmp_path / 'python3'
    interpreter.symlink_to(sys.executable)
    mode = dict(experiment_mode='local')
    argv = [str(interpreter), '-I', '-B']
    policy = dict(mode, execution_config=dict(executor='local_execution:command', configuration=dict(run_argv=argv)))
    assert mac_input_view.managed_executor(mode, policy) == 'local_execution:command'
    assert any(Path(sys.base_prefix).resolve().is_relative_to(root)
               for root in mac_command.python_environment(python_environment.runtime_roots(str(interpreter))))
    argv.append('-c')
    assert mac_input_view.managed_executor(mode, policy) is None


def test_mac_snapshot_rechecks_material_and_relative_name(tmp_path):
    from scidiscovery.research_loop import mac_command
    source = tmp_path / 'nested/value'
    source.parent.mkdir()
    source.write_text('original')
    item = dict(e.proof(source), name='nested/value')
    facts = dict(root=tmp_path.parent, work=tmp_path, job={})
    run = tmp_path / 'run'
    assert mac_command._snapshot_files({}, tmp_path, run, [item], facts=facts) == {source}
    assert (run / item['name']).samefile(source)
    source.write_text('changed data')
    with pytest.raises(e.IntegrityError):
        mac_command._snapshot_files({}, tmp_path, run, [item], facts=facts)
    with pytest.raises(e.IntegrityError):
        mac_command._snapshot_files({}, tmp_path, run, [dict(item, name='../outside')], facts=facts)


def test_homebrew_runtime_captures_only_versioned_library_files(monkeypatch):
    from scidiscovery.research_loop import python_environment as python
    cellar = Path('/opt/homebrew/Cellar')
    python_path = cellar / 'python@3.12/3.12.5/bin/python3.12'
    exact = str(cellar / 'openssl@3/3.5.0/lib/libcrypto.3.dylib')
    calls = []

    def probe(prefix, request, **kwargs):
        calls.append((prefix, request))
        return [exact, '/opt/homebrew/lib/other.dylib', '/tmp/private.dylib',
                str(cellar / 'pkg/1/lib/../private.dylib'), str(cellar / 'pkg/1/share/other.dylib')]

    monkeypatch.setattr(python, '_probe', probe)
    assert python.darwin_runtime_files('/venv/bin/python', Path('/usr/bin/python3'), ['/venv']) == []
    assert python.darwin_runtime_files('/venv/bin/python', python_path, ['/venv']) == [exact]
    assert calls == [(['/venv/bin/python', '-I', '-B', '-S'], dict(phase='dylibs'))]
