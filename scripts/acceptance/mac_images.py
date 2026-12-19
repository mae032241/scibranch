"""Build pinned Harbor task images in Colima and check each offline."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

from harbor_execution.harbor_agent import task_shape

LOCK = json.loads(Path(__file__).with_suffix('.json').read_text())
DOCKER = ['docker', '--context', 'colima']


def inspect(ref):
    raw = subprocess.check_output([*DOCKER, 'image', 'inspect', ref])
    image, = json.loads(raw)
    if (image['Os'], image['Architecture']) != ('linux', 'arm64'):
        raise ValueError(f'Unexpected platform for {ref}')
    return image['Id']


def base_tag(digest):
    return 'scid-local/base:' + digest[7:19]


def pull_bases():
    for base, digest in LOCK['bases'].items():
        repo = base.split(':')[0]
        ref = f'{repo}@{digest}'
        subprocess.run([*DOCKER, 'pull', '--platform=linux/arm64', ref], check=True)
        if inspect(ref) != digest:
            raise ValueError(f'Unexpected manifest for {ref}')
        subprocess.run([*DOCKER, 'tag', ref, base_tag(digest)], check=True)


def omit_host_agent_install(source):
    """Only omit a reviewed standalone install, never a mixed dependency layer."""
    packages = ['@openai/codex@0.144.6', '@anthropic-ai/claude-code@2.1.220']
    command = ['RUN', 'npm', 'install', '-g', '--omit=dev', *packages,
               '&&', 'npm', 'cache', 'clean', '--force',
               '&&', 'codex', '--version', '&&', 'claude', '--version']
    for layer in re.finditer(r'^RUN npm install (?:.*\\\n)*.*$', source, re.M):
        if layer[0].replace('\\\n', ' ').split() == command:
            return source[:layer.start()] + source[layer.end():], packages
    return source, []


def render(source):
    bases = {}

    def resolve(match):
        base = match[1]
        digest = LOCK['bases'][base]
        local = base_tag(digest)
        if inspect(local) != digest:
            raise ValueError(f'Unexpected manifest for {local}')
        bases[base] = digest
        return 'FROM ' + local

    prepared = {pin: filename for pin, filename in LOCK['prepared_bases'].items()
                if pin in source.split()}
    pattern = r'^FROM[ \t]+(\S+)'
    if prepared:
        filename, = prepared.values()
        recipe = Path(__file__).with_name(filename).read_text()
        base = re.findall(pattern, recipe, re.M)[-1]
        if set(re.findall(pattern, source, re.M)) != {base}:
            raise ValueError('Wheel runtime must preserve the task base')
        runtime = re.sub(pattern, resolve, recipe, flags=re.M)
        text = runtime + re.sub(pattern, 'FROM scid_runtime', source, flags=re.M)
    else:
        text = re.sub(pattern, resolve, source, flags=re.M)
    if not bases:
        raise ValueError('No base image')
    wheels = {}
    for pin, url in LOCK['cpu_wheels'].items():
        text, count = re.subn(r'(?<!\S)' + re.escape(pin) + r'(?!\S)', url, text)
        if count:
            wheels[pin] = url
    return text, bases, wheels, prepared


DEPENDENCY_CHECKS = {
    'pymatgen==2024.8.9': (
        'from importlib.metadata import version; from pymatgen.core import Lattice; '
        'assert version("pymatgen") == "2024.8.9" and Lattice.cubic(2).volume == 8'
    ),
    'h5py==3.11.0': (
        'import h5py, numpy; assert h5py.__version__ == "3.11.0"; '
        'f = h5py.File("/tmp/check.h5", "w"); f["values"] = numpy.arange(3); '
        'f.close(); assert h5py.File("/tmp/check.h5")["values"][:].sum() == 3'
    ),
    'torch==2.5.1+cpu': (
        'import torch; assert torch.__version__.split("+")[0] == "2.5.1" '
        'and torch.version.cuda is None and torch.ones(2).sum().item() == 2'
    ),
}


def probe(task, role, image, dependencies):
    if role == 'tests':
        check = 'test -s /tests/test.sh && bash -n /tests/test.sh'
        paths = []
    else:
        shape = task_shape(task)
        projection = shape['workspace_projection']
        paths = [str(Path(projection['source']) / name)
                 for name in projection['copy'] + projection['share']]
        check = 'test -x "$1"; shift; for p do test -r "$p" || { echo "$p"; exit 1; }; done'
        paths.insert(0, shape['argv'][0])
    subprocess.run([*DOCKER, 'run', '--pull=never', '--rm', '--network=none',
                    '--cpus=1', '--memory=512m', '--pids-limit=64', '--entrypoint=/bin/sh',
                    image, '-ec', 'test "$(uname -m)" = aarch64; ' + check, 'check', *paths],
                   check=True, timeout=60)

    for pin in dependencies:
        subprocess.run([*DOCKER, 'run', '--rm', '--pull=never', '--network=none',
                        '--cpus=1', '--memory=1g', '--pids-limit=64', image,
                        'python', '-c', DEPENDENCY_CHECKS[pin]], check=True, timeout=60)


def build(repo, output, target):
    task, role = target.parent.name, target.name
    name = f'{task}-{role}'
    receipt = output / (name + '.json')
    receipt.unlink(missing_ok=True)
    print('START', name, flush=True)
    try:
        with tempfile.TemporaryDirectory(dir=output) as tmp, (output / (name + '.log')).open('wb') as log:
            # Use only committed files, including for COPY . in verifier images.
            command = ['git', '-C', repo, '-c', 'tar.umask=0022', 'archive',
                       LOCK['commit'] + ':' + str(target)]
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log) as archive:
                with tarfile.open(fileobj=archive.stdout, mode='r|') as stream:
                    stream.extractall(tmp, filter='data')
                if archive.wait():
                    raise ValueError('git archive failed')
            source, omitted = omit_host_agent_install((Path(tmp) / 'Dockerfile').read_text())
            text, bases, wheels, prepared = render(source)
            tag = f'scid-local/{name}:' + LOCK['commit'][:8]
            if omitted:
                tag += '-host-agent'
            if wheels or prepared:
                tag += '-arm64-cpu'
            subprocess.run([*DOCKER, 'build', '--platform=linux/arm64', '--progress=plain',
                            '-t', tag, '-f', '-', tmp], input=text.encode(), stdout=log,
                           stderr=subprocess.STDOUT, check=True)
        image = inspect(tag)
        probe(task, role, image, wheels.keys() | prepared.keys())
        if omitted:
            subprocess.run([*DOCKER, 'run', '--rm', '--pull=never', '--network=none', image,
                            'sh', '-ec', 'for tool in codex claude; do if command -v "$tool"; '
                            'then exit 1; fi; done; python -m pip check'], check=True, timeout=60)
        result = dict(omitted_host_tools=omitted, commit=LOCK['commit'], target=str(target), bases=bases,
                      cpu_wheels=wheels, prepared_bases=prepared, tag=tag, image=image)
        receipt.write_text(json.dumps(result, indent=2) + '\n')
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print('FAIL', name, exc, flush=True)
        return False
    print('PASS', name, image, flush=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--task', action='append', choices=[Path(p).name for p in LOCK['tasks']])
    parser.add_argument('--role', choices=('environment', 'tests'))
    parser.add_argument('--jobs', type=int, default=2)
    parser.add_argument('--pull-bases', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    os.environ['BUILDX_CONFIG'] = str(args.output.resolve() / 'buildx')
    if args.pull_bases:
        pull_bases()
    tasks = [Path(p) for p in LOCK['tasks'] if not args.task or Path(p).name in args.task]
    roles = [args.role] if args.role else ['environment', 'tests']
    targets = [path / role for path in tasks for role in roles]
    with ThreadPoolExecutor(args.jobs) as pool:
        results = list(pool.map(lambda path: build(args.repo, args.output, path), targets))
    print(f'{sum(results)}/{len(results)} passed')
    return int(not all(results))


if __name__ == '__main__':
    raise SystemExit(main())
