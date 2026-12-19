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
CALCULATE = """
import errno, json, os, platform
from pathlib import Path
source = Path('/inputs/number')
number = int(source.read_text())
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
(output/'answer').write_text(str(2 * number))
(output/'result.json').write_text(json.dumps(dict(version=1,
    metrics=[dict(name='answer', value=2 * number, direction='maximize')],
    outputs=[dict(path='artifacts/answer', label='answer')], candidates=[])))
"""


def exercise(base, container, name, source, seconds):
    scope = dict(step=1, role='W', job_ref=dict(path=str(base/'job.json')),
        execution_key=dict(path=str(base/'intent.json')), mechanism_ref=None, handoff_protocol=protocol.CURRENT)
    options = configure(dict(container_id=container, docker_argv=DOCKER,
        container_root='/tmp/scid', max_seconds=30), None, binding='experiment')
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='scid-local/python:3.12-arm64')
    args = parser.parse_args()
    trial = Path(__file__).resolve().parents[2]/'.trial'
    trial.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='mac-colima-', dir=trial))
    print('Trial', base, flush=True)
    inputs = base/'inputs'
    inputs.mkdir()
    (inputs/'number').write_text('21')
    container = subprocess.check_output([*DOCKER, 'run', '--pull=never', '--rm', '-d', '--network=none',
        '--cpus=1', '--memory=512m', '--pids-limit=64', '--mount', f'type=bind,src={inputs},dst=/inputs,readonly',
        args.image, 'sleep', '180'], text=True, timeout=20).strip()
    try:
        exercise(base, container, 'calculate', CALCULATE, 20)
        if (inputs/'number').read_text() != '21':
            raise RuntimeError('Input changed')
        for action, seconds in [('cancel', 20), ('timeout', 3)]:
            exercise(base, container, action, 'import time; time.sleep(60)', seconds)
    finally:
        subprocess.run([*DOCKER, 'rm', '-f', container], check=True, timeout=20, stdout=subprocess.DEVNULL)
    print('PASS Colima calculation, collection, cancellation, timeout and cleanup')


if __name__ == '__main__':
    main()
