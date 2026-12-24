"""Exercise the installed Docker executor against a disposable, offline Colima container."""
import argparse
from pathlib import Path
import subprocess
import tempfile
import time

from docker_execution.config import configure
from docker_execution.experiments import DockerExecution
from scidiscovery.operations.execution import LocalFileDescriptor
from scidiscovery.research_loop import experiments as e, protocol

DOCKER = ['docker', '--context', 'colima']
PROJECTION = dict(source='/inputs', copy=['starter/factor'], share=['data'])
CALCULATE = """
import errno, json, os, platform
from pathlib import Path
source = Path('project/data/number')
assert source.samefile('/inputs/data/number')
assert not Path('project/unselected').exists()
factor = Path('project/starter/factor')
original = Path('/inputs/starter/factor')
assert not factor.is_symlink() and not factor.samefile(original)
assert factor.read_text() == original.read_text() == '1'
factor.write_text('2')
assert original.read_text() == '1'
answer = int(source.read_text()) * int(factor.read_text())
try:
    source.write_text('0')
except OSError as error:
    assert error.errno == errno.EROFS
else:
    raise RuntimeError('Input mount is writable')
assert platform.machine() == 'aarch64'
assert not any(name in os.environ for name in ('PI_CODING_AGENT_DIR', 'CODEX_HOME', 'OPENAI_API_KEY'))
assert not Path('/var/run/docker.sock').exists()
output = Path('artifacts')
output.mkdir(exist_ok=True)
(output/'answer').write_text(str(answer))
(output/'result.json').write_text(json.dumps(dict(version=1,
    metrics=[dict(name='answer', value=answer, direction='maximize')],
    outputs=[dict(path='artifacts/answer', label='answer')], candidates=[])))
"""


def exercise(base, container, name, source, seconds):
    scope = dict(step=1, role='W', job_ref=dict(path=str(base/'job.json')),
        execution_key=dict(path=str(base/'intent.json')), mechanism_ref=None, handoff_protocol=protocol.CURRENT)
    options = configure(dict(container_id=container, docker_argv=DOCKER,
        container_root='/tmp/scid', workspace_projection=PROJECTION, max_seconds=30), None, binding='experiment')
    config = e.freeze(dict(options, record_dir=str(base/'records'), scope=scope,
        admission=dict(version=1, mode='hard')), 'docker_execution:experiment')
    interface = config.pop('execution_interface')
    adapter = DockerExecution(config, frozen_interface=interface)
    script = base/(name+'.py')
    script.write_text(source)
    descriptor = LocalFileDescriptor(name=name, local_path=str(script),
        size_bytes=script.stat().st_size, media_type='text/x-python')
    prepared = adapter.prepare(descriptor, preparation_profile='research_loop.v1',
                               exchange_directory=adapter.records.root)
    metadata = adapter.acceptance_metadata(prepared, command_options=dict(timeout_seconds=seconds))
    accepted = adapter.records.accept(prepared, metadata, interface)
    adapter.dispatch_lease(accepted)
    adapter.submit(prepared)
    if name == 'cancel':
        adapter.cancel(name)
    end = time.monotonic() + 35
    while time.monotonic() < end:
        state = adapter.backend.state(name)
        if state['state'] in ('succeeded', 'failed', 'cancelled'):
            break
        time.sleep(.2)
    else:
        raise RuntimeError(f'{name} did not terminate')
    print(name, state['state'], state.get('reason'), state.get('cleanup_confirmed'), flush=True)
    if not state['cleanup_confirmed']:
        raise RuntimeError('Unconfirmed process cleanup')
    if name == 'calculate':
        result = adapter.result(name)
        if result['status'] != 'known_success' or result['result']['metrics'][0]['value'] != 42:
            raise RuntimeError(f"Collection failed: {result['status']}")
        if (adapter.records.directory(name)/'outputs/answer').read_text() != '42':
            raise RuntimeError('Collected output differs from the calculation')
        if adapter.result(name) != result:
            raise RuntimeError('Repeated collection changed the result')
    elif name == 'cancel' and state['state'] != 'cancelled':
        raise RuntimeError('Cancellation failed')
    elif name == 'timeout' and state.get('reason') != 'timeout':
        raise RuntimeError('Timeout failed')


def check_bridge(base, container, provider, *, live=False):
    """Use an accepted Worker job. Only explicit live mode submits a model request."""
    import sys
    from scidiscovery.research_loop import backends, native_execution, experiment_client, session_store
    from scidiscovery.research_loop.storage_policy import Deadline
    from scidiscovery.research_loop import (accepted_budget, budget, contracts as c, controller,
        execution, search, shared_input_views as views, worker_execution_bridge as bridge)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'tests/research_loop'))
    try:
        from test_history_handoff import finish
        from test_nonlocal_execution_observation import research_path
    finally:
        sys.path.pop(0)
    public = base/'public'
    public.mkdir()
    objective = public/'objective.md'
    objective.write_text('Double the observation.')
    root = base/'instance'
    pi = provider == 'pi'
    profile = dict(model='openai-codex/gpt-6.1-sol' if pi else 'gpt-6.1-sol', reasoning_effort='low',
                   service_tier=None if pi else 'default')
    controller.prepare(root, objective, public, [provider], native_backend=provider, **profile,
        max_tokens=30000, max_seconds=180, max_steps=4, search_policy=None, experiment_mode='local',
        native_options=dict(workspace='workspace-write', network=pi, web='disabled', subagents=False),
        execution_config=dict(executor='docker_execution:experiment', configuration=dict(
            container_id=container, container_root='/tmp/scid-bridge', docker_argv=DOCKER,
            workspace_projection=PROJECTION, max_seconds=30)))
    finish(root, 1, 'H', [], action='experiment')
    instruction = """Run one synthetic calibration through the provided exp command.
The code and research declaration have been staged. Use exactly this command once from the workspace:
exp run --script code/run.py --new-plan --research work/research-1.json
Do not change the code or run it directly. Read the retained answer in the returned output directory.
Write the integer to artifacts/answer.txt and report it with the experiment reference and the
limitation that this is a synthetic test. Use stage_intent decision. Do not retry, use Docker
directly, access credentials, browse the network or consult another agent."""
    job = c.build_job(root, 2, 'W', [1], instruction if live else '')
    record = execution.record(root, 2)
    work = c.workspace(root, 2)
    c.write(root/'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'macOS Docker bridge acceptance')
    (work/'code').mkdir(exist_ok=True)
    (work/'code/run.py').write_text(CALCULATE)
    research = research_path(root, '1')
    if live:
        check_live(root, work, provider)
        return
    node = budget.accept_node(root, job)
    anchor = dict(budget_slice=node) if node is not None else dict(search_slice=search.accept(root, job))
    accepted_budget.accept_native(root, 2, record, dict(task_ref=c.record_ref(root/'jobs/002.json'), **anchor))
    selected = c.settings(root)['execution_config']
    path = work/'work/experiment-config.json'
    config = e.configure(root, 2, selected['executor'], selected['configuration'], path)
    directory = work/bridge.SUBMISSION_DIRECTORY
    launcher = views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory', str(directory),
        '--same-turn-wait', '--'])
    settings = c.settings(root)
    policy = backends.role_settings(settings, job=job)
    backend = backends.selected(policy).for_job(job)
    home = execution.home_for_launch(root, 2, intent={}, settings=policy)
    session_store.prepare_launch(backend, policy, home)
    backend.bind_attempt(home, work)
    args = backend.launch(profile, work, record/'result.pending.json', None, 'test')
    args = backend.experiment_tool_path(args, experiment_client.child_path(launcher))
    backend.stage_notice(work)
    native = native_execution.load_native_facts(record, task_ref=c.record_ref(root/'jobs/002.json'))
    native['experiment_launcher'] = launcher
    facts = views.load_source_facts(root, job, work, policy=settings, native=native)
    args, launch = backend.prepare_execution(root, 2, record, work, home, args,
        resume_position=None, job=job, intent=native['intent'], settings=policy,
        source_facts=facts, selected_code=[], material_sources={})
    with bridge.serve(directory, path, work, launch=launch):
        context = Deadline(30)
        acquired = backend.load_launch_facts(root, job, work, home=home, args=args,
            context=context, selected_code=[], source_facts=facts, policy=policy)
        try:
            command = ['exp', 'run', '--script', 'code/run.py', '--new-plan', '--research', research]
            if pi:
                import os
                import shlex
                from scidiscovery.research_loop import mac_pi_host
                binary = acquired['launcher']
                sdk = (binary.parent.parent/'libexec/bin/pi').resolve(strict=True).parents[1]/'core/tools/bash.js'
                probe = """
import {pathToFileURL} from 'node:url';
const {createBashTool} = await import(pathToFileURL(process.argv[1]));
const result = await createBashTool(process.cwd()).execute('probe', {command:process.argv[2],timeout:55});
if (result.structuredContent.exit_code !== 0) {
  console.error(result.structuredContent.output.slice(-1200));
  process.exit(1);
}
"""
                env = mac_pi_host.environment()
                env['PATH'] = str(launcher.parent)+os.pathsep+env['PATH']
                subprocess.run(['node', '--input-type=module', '-e', probe, sdk, shlex.join(command)],
                               cwd=work, env=env, check=True, timeout=60)
            else:
                from scidiscovery.research_loop import mac_codex
                env = dict(HOME=str(home), CODEX_HOME=str(home), PATH=experiment_client.child_path(launcher))
                command = [str(acquired['binary']), *acquired['flags'], 'sandbox', '-P', mac_codex.PROFILE,
                           '-C', str(work), '--', *command]
                if subprocess.run(command, cwd=work, env=env, timeout=60).returncode:
                    raise RuntimeError('Codex sandbox exp failed')
        finally:
            acquired['release_view'](root, work)
    original = verify_bridge(work, config)
    # Startup reconciles a retained submission. It must not dispatch another call.
    with bridge.serve(directory, path, work, launch=launch):
        if verify_bridge(work, config) != original or len(e.Records(config).calls()) != 1:
            raise RuntimeError('Bridge restart changed the accepted call')
    print('PASS', provider, 'exp dispatch, retained output, bridge restart and cleanup')


def check_live(root, work, provider):
    from scidiscovery.research_loop import contracts as c, execution, experiment_client, native
    from scidiscovery.research_loop.local_experiments import artifact_directory
    print('Submitting W002', provider, flush=True)
    native.execute_native(root, 2)
    record = execution.record(root, 2)
    outcome = c.native_outcome(record)
    enforcement = 'mac_pi_host' if provider == 'pi' else 'mac_codex_profile'
    if (outcome.get('native_backend') != provider or outcome.get('returncode') != 0
            or outcome.get('stop_reason') or not outcome.get('terminal_observed')
            or outcome.get('shared_inputs', {}).get('enforcement') != enforcement):
        raise RuntimeError('Missing terminal Worker receipt')
    path = work/'work/experiment-config.json'
    config = experiment_client.resolve(path, c.read(c.regular(path)))
    calls = e.Records(config).calls()
    if len(calls) != 1:
        raise RuntimeError('Expected one managed experiment')
    answer = artifact_directory(config, calls[0].name)/'answer'
    if (c.regular(answer, limit=16).read_text() != '42'
            or c.regular(work/'artifacts/answer.txt', limit=16).read_text().strip() != '42'):
        raise RuntimeError('Worker handoff differs from the original experiment')
    print('PASS', provider, 'W002 native turn, managed Docker call and retained answer')


def verify_bridge(work, config):
    from scidiscovery.research_loop import contracts as c, worker_execution_bridge as bridge
    from scidiscovery.research_loop.local_experiments import artifact_directory
    receipt = c.read(c.regular(work/bridge.SUBMISSION_DIRECTORY/'response.json'))
    result = receipt['result']
    if receipt['code'] or result['status'] != 'known_success':
        raise RuntimeError('The bridge did not confirm terminal success')
    answer = artifact_directory(config, result['call_id'])/'answer'
    if c.regular(answer, limit=16).read_text() != '42':
        raise RuntimeError('Missing retained Worker output')
    return result['call_id']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='scid-local/python:3.12-arm64')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--live', action='store_true', help='Submit one real Worker with the Codex model')
    modes.add_argument('--bridge', action='store_true', help='Run the Worker exp client on macOS')
    parser.add_argument('--backend', choices=['pi', 'codex'], default='pi')
    args = parser.parse_args()
    # Check the selected daemon before allocating trial files or submitting work.
    try:
        subprocess.run([*DOCKER, 'info', '--format', '{{.ServerVersion}}'],
                       check=True, stdout=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit('Colima Docker API unavailable. Check docker --context colima info. '
                         'If stopped, run env -u SSH_AUTH_SOCK colima start. No trial started.') from error
    trial = Path(__file__).resolve().parents[2]/'.trial'
    trial.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='mac-colima-', dir=trial))
    print('Trial', base, flush=True)
    inputs = base/'inputs'
    originals = {'data/number': '21', 'starter/factor': '1', 'unselected': 'omitted'}
    for name, value in originals.items():
        path = inputs/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    container = subprocess.check_output([*DOCKER, 'run', '--pull=never', '--rm', '-d', '--network=none',
        '--cpus=1', '--memory=512m', '--pids-limit=64', '--mount', f'type=bind,src={inputs},dst=/inputs,readonly',
        args.image, 'sleep', '600' if args.live else '180'], text=True, timeout=20).strip()
    try:
        if args.bridge or args.live:
            check_bridge(base, container, args.backend, live=args.live)
        else:
            exercise(base, container, 'calculate', CALCULATE, 20)
            for action, seconds in [('cancel', 20), ('timeout', 3)]:
                exercise(base, container, action, 'import time; time.sleep(60)', seconds)
    finally:
        subprocess.run([*DOCKER, 'rm', '-f', container], check=True, timeout=20, stdout=subprocess.DEVNULL)
    if any((inputs/name).read_text() != value for name, value in originals.items()):
        raise RuntimeError('Host inputs changed')
    print('PASS Colima workspace projection, unchanged originals and cleanup')
    if not (args.bridge or args.live):
        print('PASS Colima calculation, collection, cancellation, timeout and cleanup')


if __name__ == '__main__':
    main()
