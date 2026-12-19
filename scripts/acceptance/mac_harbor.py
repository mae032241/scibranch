"""Offline Harbor SDK and SciBranch binding smoke test using a local Colima image."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from harbor_execution.batch import project_resources
from harbor_execution.cached_image import bind_cached_image, forbid_build_and_pull
from harbor_execution.harbor_agent import bind_main_container
from harbor_execution.native_agent import NativeCodexHarborAgent, command


async def check(base):
    session = 'scid-harbor-' + uuid4().hex
    image = 'scid-local/python:3.12-arm64'
    image_id = (await command(['docker', 'image', 'inspect', '--format', '{{.Id}}', image])).decode().strip()
    directory = base/'environment'
    directory.mkdir()
    (directory/'Dockerfile').write_text('FROM scratch\n')
    overlay = base/'offline.json'
    overlay.write_text(json.dumps(dict(services=dict(main=dict(network_mode='none', pids_limit=64)))))
    paths = TrialPaths(base/'trial')
    paths.mkdir()
    environment = DockerEnvironment(directory, session, session, paths,
        EnvironmentConfig(cpus=1, memory_mb=512), extra_docker_compose=[overlay])
    bind_cached_image(environment, image_id)
    forbid_build_and_pull(environment, None)
    try:
        await environment.start(force_build=False)
        # Synthetic layout only. No original task data, solver or verifier.
        await environment._run_docker_compose_command(['exec', '-T', 'main', 'mkdir', '-p', '/app/data'])
        binding = await bind_main_container(environment, base, 'inverse-waveguide-shape')
        metadata, = json.loads(await command(['docker', 'inspect', binding['container_id']]))
        if metadata['Image'] != image_id or metadata['HostConfig']['NetworkMode'] != 'none':
            raise RuntimeError('Unexpected image or network mode')
        print('PASS installed Harbor, offline Compose and SciBranch main container binding')
        native = NativeCodexHarborAgent(paths.agent_dir, max_seconds=60, max_tokens=None,
                                        command_mode='shell')
        await native.setup(environment)
        try:
            if native.binding['container_id'] != binding['container_id']:
                raise RuntimeError('Native and framework agents bound different containers')
            print('PASS native setup and task process inventory')
        finally:
            native.workspace.rmdir()
    finally:
        await environment.stop(delete=True)
        if any((await project_resources(session)).values()):
            raise RuntimeError('Harbor Compose resources remain')
    print('PASS Harbor project cleanup')


if __name__ == '__main__':
    os.environ['DOCKER_CONTEXT'] = 'colima'
    trial = Path(__file__).resolve().parents[2]/'.trial'
    trial.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='mac-harbor-sdk-', dir=trial))
    print('Trial', base, flush=True)
    asyncio.run(check(base))
