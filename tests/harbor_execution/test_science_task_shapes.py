"""Public task transport contracts; synthetic bytes supply no scientific answers."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
import types

import pytest


PLUGIN = Path(__file__).resolve().parents[2] / 'plugins/harbor_execution'
TEMPLATE = PLUGIN / 'harbor_execution/examples/symbolic-regression.research.toml'
CONTRACTS = {
    'diag-chipseq': dict(inputs=[f'/app/data/{name}.tsv' for name in (
        'sample_metadata', 'host_ip_counts', 'spikein_ip_counts', 'input_reference_counts',
        'input_reference_region_counts', 'peak_metadata')], public=[],
        outputs=[f'/app/output/{name}.tsv' for name in ('sample_qc', 'experiment_summary', 'peak_effects')]),
    'genomic-model-ranking': dict(inputs=[f'/app/data/{name}.csv' for name in (
        'examples', 'candidate_scores', 'baseline_evaluation')], public=[],
        outputs=[f'/app/submission/{name}' for name in ('predictions.csv', 'model_ranking.json', 'predict.py')]),
    'eeg-erp-recovery': dict(inputs=[f'/app/data/{name}' for name in (
        'eeg.npy', 'stimulus_trigger.npy', 'events.tsv', 'channels.tsv', 'metadata.json',
        'dev_reference_features.csv')], public=['/app/data/metadata.json'],
        outputs=[f'/app/results/{name}' for name in ('erp_features.csv', 'erp_waveforms.csv', 'qc_report.json')]),
    'ode-law-discovery': dict(inputs=[f'/data/{name}' for name in (
        'train_trajectories.csv', 'validation_trajectories.csv', 'test_initial_conditions.csv',
        'metadata.json', 'grammar.json', 'check_submission.py')],
        public=[f'/data/{name}' for name in ('metadata.json', 'grammar.json', 'check_submission.py')],
        outputs=[f'/results/{name}' for name in ('equations.json', 'predictions.csv', 'report.md')]),
    'xrd-multiphase-qpa': dict(inputs=[f'/workspace/data/{name}' for name in (
        'patterns/', 'cifs/', 'grain_size_um.json', 'internal_standard.json', 'instrument.json', 'xrf.json')],
        public=[f'/workspace/data/{name}' for name in (
            'grain_size_um.json', 'internal_standard.json', 'instrument.json', 'xrf.json')],
        outputs=['/workspace/output/results.csv']),
}


@pytest.fixture
def entry(monkeypatch):
    for name in ('harbor', 'harbor.agents', 'harbor.agents.base', 'harbor.environments',
                 'harbor.environments.docker', 'harbor.environments.docker.docker'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    class BaseAgent:
        def __init__(self, logs_dir, model_name=None, **kwargs):
            self.model_name, self.extra_env = model_name, {}
    sys.modules['harbor.agents.base'].BaseAgent = BaseAgent
    sys.modules['harbor.environments.docker.docker'].DockerEnvironment = object
    monkeypatch.syspath_prepend(str(PLUGIN))
    spec = importlib.util.spec_from_file_location('harbor_execution._science_task_entry', PLUGIN / 'harbor_execution/harbor_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('profile, expected, navigation_facts', [
    ('symbolic-regression', dict(runtime='python', argv=['/usr/local/bin/python', '-B', '-u'],
        public_files=[('/app/regressor.py', 'regressor.py')], artifact='/app/regressor.py', bundle=False),
        ('/app/regressor.py', '/app/training_data.npz')),
    ('highdim-mediation-debiasing', dict(runtime='shell', argv=['/usr/bin/Rscript', '--vanilla'],
        public_files=[('/root/project/' + name, name) for name in
            ('starter_code.R', 'helper_functions.R', 'evaluation_contract.md', 'run_public_check.R')],
        artifact='/root/project', bundle=True, bundle_files={name: '/root/project/' + name
            for name in ('starter_code.R', 'helper_functions.R')}),
        ('/root/project', 'starter_code.R', 'helper_functions.R', 'evaluation_contract.md',
            'run_public_check.R', 'utils::tar')),
    ('small-area-equivalence', dict(runtime='python', argv=['/usr/local/bin/python', '-B', '-u'],
        public_files=[('/root/' + name, name) for name in
            ('draw_contract.py', 'task_contract.json', 'validate_submission.py')],
        artifact='/app/small_area_submission', bundle=True),
        ('/root', '/root/development', 'draw_contract.py', 'task_contract.json',
            'validate_submission.py', '/app/small_area_submission', 'solve.py')),
])
def test_original_regression_and_statistics_transport_contracts(entry, profile, expected, navigation_facts):
    shape = entry.task_shape(profile)
    assert {name: shape[name] for name in expected} == expected
    assert shape.get('bundle_files') == expected.get('bundle_files')
    assert not shape.get('bundle_roots')
    assert shape.get('readable_delivery', False) is False
    navigation = entry.task_navigation(profile)
    assert all(fact in navigation for fact in navigation_facts)
    assert all(name not in navigation for name in ('ground_truth', 'generate_data.py', '/tests/', '/solution/'))


@pytest.mark.parametrize('profile', ['symbolic-regression', 'highdim-mediation-debiasing'])
def test_task_shapes_return_independent_nested_mutable_values(entry, profile):
    from copy import deepcopy
    first = entry.task_shape(profile)
    second = entry.task_shape(profile)
    expected = deepcopy(second)
    first['argv'].append('mutated argument')
    first['public_files'].append(('/mutated/public', 'mutated'))
    first['runtime'] = 'mutated runtime'
    if 'bundle_files' in first:
        first['bundle_files']['mutated'] = '/mutated/delivery'
    assert second == entry.task_shape(profile) == expected


def test_holdout_profile_shapes_copy_mapping_values_and_opt_in_public_readability(entry):
    assert entry.HOLDOUT12_PROFILES
    for profile in entry.HOLDOUT12_PROFILES:
        shape = entry.task_shape(profile)
        assert shape['readable_delivery'] is True
        original = entry.task_shape(profile)
        for name in ('argv', 'public_files', 'bundle_files', 'bundle_roots'):
            if name in shape:
                shape[name].clear()
        assert entry.task_shape(profile) == original


@pytest.mark.parametrize('profile', ['unsupported', '', None, []])
@pytest.mark.parametrize('function', ['task_shape', 'task_navigation'])
def test_unknown_task_profiles_keep_the_original_rejection(entry, function, profile):
    with pytest.raises(ValueError):
        getattr(entry, function)(profile)


def _tar_bytes(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for name, payload in files:
            item = tarfile.TarInfo(name)
            if isinstance(payload, bytes):
                item.size = len(payload)
                archive.addfile(item, io.BytesIO(payload))
            else:
                item.type = payload[1]
                item.linkname = 'predictions.csv'
                archive.addfile(item)
    return stream.getvalue()


def test_real_preparation_accepts_empty_public_directory_with_separate_objective(tmp_path):
    from scidiscovery.research_loop import research_config
    public = tmp_path / 'public'
    public.mkdir()
    (tmp_path / 'objective.md').write_text('The original scientific objective.')
    config = tmp_path / 'research.toml'
    config.write_text('''version = 1
[research]
root = "instance"
objective = "objective.md"
public_root = "public"
[agent]
launcher = ["never-launched"]
[budget]
max_tokens = 1000
max_seconds = 120
max_steps = 8
''')
    research_config.prepare(config, validate_only=True)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('profile', CONTRACTS)
def test_navigation_binds_only_declared_public_inputs_and_original_delivery_paths(entry, profile):
    contract = CONTRACTS[profile]
    shape = entry.task_shape(profile)
    navigation = entry.task_navigation(profile)
    assert shape['runtime'] == 'python'
    python = '/usr/bin/python3' if profile == 'ode-law-discovery' else '/usr/local/bin/python'
    assert shape['argv'] == [python, '-B', '-u']
    assert shape['public_files'] == [(path, Path(path).name) for path in contract['public']]
    assert not shape.get('bundle_roots')
    assert shape.get('readable_delivery', False) is False
    assert all(path in navigation for path in contract['inputs'] + contract['outputs'])
    assert all(name not in navigation for name in ('ground_truth', 'generate_data.py', '/tests/', '/solution/'))
    if len(contract['outputs']) > 1:
        assert shape['bundle'] is True
        assert shape['artifact'] == str(Path(contract['outputs'][0]).parent)
        assert shape['bundle_files'] == {Path(path).name: path for path in contract['outputs']}
    else:
        assert shape['bundle'] is False
        assert shape['artifact'] == contract['outputs'][0]


BUNDLED = [profile for profile, contract in CONTRACTS.items() if len(contract['outputs']) > 1]


@pytest.mark.parametrize('profile', ['diag-chipseq', 'ode-law-discovery'])
def test_binding_probes_each_original_task_interpreter(entry, monkeypatch, tmp_path, profile):
    full = 'a' * 64
    class Environment:
        session_id, context_id = 'Science_Trial', 'science-context'
        @classmethod
        def runtime(cls):
            return types.SimpleNamespace(engine=('docker',))
        async def _run_docker_compose_command(self, command, **kwargs):
            assert command == ['ps', '--all', '--quiet', 'main']
            return types.SimpleNamespace(stdout=full[:12])
        def _resolve_user(self, _value):
            return None
    commands = []
    async def command(argv, **kwargs):
        commands.append(argv)
        if argv[1] == 'inspect':
            return json.dumps([dict(Id=full, State=dict(Running=True), Config=dict(User='',
                Labels={'com.docker.compose.service': 'main',
                        'com.docker.compose.project': 'science_trial'}))])
        python = '/usr/bin/python3' if profile == 'ode-law-discovery' else '/usr/local/bin/python'
        assert argv[:8] == ['docker', 'exec', '--user', '0', full, python, '-I', '-c']
        assert "os.geteuid()==0" in argv[8]
        return 'scid-tools: python3\nscid-original-environment-ok\n'
    monkeypatch.setattr(entry, 'DockerEnvironment', Environment)
    monkeypatch.setattr(entry, 'version', lambda name: '0.25.0')
    monkeypatch.setattr(entry, '_command', command)
    binding = asyncio.run(entry.bind_main_container(Environment(), tmp_path, profile))
    assert binding['container_id'] == full
    assert [argv[1] for argv in commands] == ['inspect', 'exec']


@pytest.mark.parametrize('profile', BUNDLED)
def test_three_file_bundle_preserves_bytes_and_exact_declared_targets(entry, tmp_path, profile):
    payloads = {Path(path).name: (path + '\n').encode() for path in CONTRACTS[profile]['outputs']}
    artifact = tmp_path / 'confirmed.tar'
    artifact.write_bytes(_tar_bytes(list(reversed(list(payloads.items())))))
    files = entry.bundle_delivery_files(artifact, profile, tmp_path / 'selected')
    assert {target: source.read_bytes() for source, target in files} == {
        path: payloads[Path(path).name] for path in CONTRACTS[profile]['outputs']}


def test_all_holdout_bundles_deliver_required_members_to_their_original_targets(entry, tmp_path):
    for profile in entry.HOLDOUT12_PROFILES:
        shape = entry.task_shape(profile)
        if not shape['bundle']:
            continue
        payloads = {member: ('authored ' + member + '\n').encode() for member in shape['bundle_files']}
        artifact = tmp_path / (profile + '.tar')
        artifact.write_bytes(_tar_bytes(list(payloads.items())))
        files = entry.bundle_delivery_files(artifact, profile, tmp_path / profile)
        assert {target: selected.read_bytes() for selected, target in files} == {
            target: payloads[member] for member, target in shape['bundle_files'].items()}


@pytest.mark.parametrize('invalid', ['missing', 'extra', 'duplicate', 'traversal', 'absolute',
                                    'nested', 'directory', 'symlink', 'hardlink', 'fifo'])
def test_invalid_exact_bundles_reject_before_materializing(entry, tmp_path, invalid):
    profile = 'genomic-model-ranking'
    files = [(Path(path).name, b'synthetic\n') for path in CONTRACTS[profile]['outputs']]
    name = files[0][0]
    if invalid == 'missing':
        files.pop()
    elif invalid == 'extra':
        files.append(('unrelated.txt', b'extra'))
    elif invalid == 'duplicate':
        files.append(files[0])
    elif invalid in {'traversal', 'absolute', 'nested'}:
        prefix = {'traversal': '../', 'absolute': '/', 'nested': 'submission/'}[invalid]
        files[0] = (prefix + name, files[0][1])
    else:
        kind = {'directory': tarfile.DIRTYPE, 'symlink': tarfile.SYMTYPE,
                'hardlink': tarfile.LNKTYPE, 'fifo': tarfile.FIFOTYPE}[invalid]
        files[0] = (name, ('type', kind))
    artifact = tmp_path / 'invalid.tar'
    artifact.write_bytes(_tar_bytes(files))
    destination = tmp_path / 'selected'
    with pytest.raises(ValueError):
        entry.bundle_delivery_files(artifact, profile, destination)
    assert not destination.exists()


def test_nested_required_file_and_authorized_helpers_preserve_bytes_and_exec_bits(entry, tmp_path):
    artifact = tmp_path / 'confirmed.tar'
    with tarfile.open(artifact, 'w') as archive:
        folder = tarfile.TarInfo('solver/')
        folder.type = tarfile.DIRTYPE
        archive.addfile(folder)
        for name, content in [('solver/amr_poisson3d.py', b'authored solver\n'),
                              ('solver/helpers/utils.py', b'authored helper\n')]:
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(content), 0o751
            archive.addfile(member, io.BytesIO(content))
    files = entry.bundle_delivery_files(artifact, 'amr-poisson-optimize', tmp_path / 'selected')
    assert {original: selected.read_bytes() for selected, original in files} == {
        '/app/solver/amr_poisson3d.py': b'authored solver\n',
        '/app/solver/helpers/utils.py': b'authored helper\n'}
    assert all(selected.stat().st_mode & 0o777 == 0o711 for selected, _ in files)


@pytest.mark.parametrize('profile, required, forbidden', [
    ('amr-poisson-optimize', 'solver/amr_poisson3d.py', 'solver/beta_field3d.py'),
    ('amr-poisson-optimize', 'solver/amr_poisson3d.py', 'solver/geom3d.py'),
    ('finite-free-stam', 'FiniteFree/Goal.lean', 'FiniteFree/Defs.lean'),
])
@pytest.mark.parametrize('suffix',['','/child.py'],ids=['original','descendant'])
def test_helper_roots_protect_declared_immutable_originals(entry, tmp_path, profile, required, forbidden, suffix):
    artifact = tmp_path / 'invalid.tar'
    artifact.write_bytes(_tar_bytes([(required, b'authored\n'), (forbidden+suffix, b'forbidden\n')]))
    destination = tmp_path / 'selected'
    with pytest.raises(ValueError, match='immutable task original'):
        entry.bundle_delivery_files(artifact, profile, destination)
    assert not destination.exists()


@pytest.mark.parametrize('invalid', ['missing', 'extra', 'traversal', 'absolute', 'symlink', 'hardlink', 'fifo'])
def test_helper_root_bundles_reject_invalid_members_before_materializing(entry, tmp_path, invalid):
    files = [('solver/amr_poisson3d.py', b'authored\n'), ('solver/helpers/utils.py', b'helper\n')]
    if invalid == 'missing':
        files.pop(0)
    elif invalid == 'extra':
        files.append(('unapproved/file.py', b'extra\n'))
    elif invalid in {'traversal', 'absolute'}:
        files[1] = (('solver/../' if invalid == 'traversal' else '/') + 'utils.py', b'invalid\n')
    else:
        kind = {'symlink': tarfile.SYMTYPE, 'hardlink': tarfile.LNKTYPE, 'fifo': tarfile.FIFOTYPE}[invalid]
        files[1] = (files[1][0], ('type', kind))
    artifact = tmp_path / 'invalid.tar'
    artifact.write_bytes(_tar_bytes(files))
    destination = tmp_path / 'selected'
    with pytest.raises(ValueError):
        entry.bundle_delivery_files(artifact, 'amr-poisson-optimize', destination)
    assert not destination.exists()


@pytest.mark.parametrize('profile', [*CONTRACTS, 'synthetic-readable-single', 'synthetic-readable-bundle'])
def test_host_run_downloads_only_explicit_public_files_and_uploads_confirmed_delivery(
        entry, monkeypatch, tmp_path, profile):
    """Exercise the real entry path with mechanical process/transport doubles."""
    readable = profile.startswith('synthetic-readable-')
    if readable:
        bundled = profile.endswith('bundle')
        contract = dict(public=[], outputs=(['/app/solver/main.py', '/app/solver/helpers/utils.py']
            if bundled else ['/app/output/results.csv']))
        shape = dict(runtime='python', argv=(entry.CONTAINER_PYTHON, '-B', '-u'),
            public_files=(), artifact='/app/solver' if bundled else contract['outputs'][0],
            bundle=bundled, readable_delivery=True)
        if bundled:
            shape.update(bundle_files={'solver/main.py': '/app/solver/main.py'},
                bundle_roots={'solver': '/app/solver'})
        monkeypatch.setattr(entry, '_TASK_PROFILES', {**entry._TASK_PROFILES,
            profile: (shape, 'Synthetic public transport contract.\n')})
    else:
        contract = CONTRACTS[profile]
    template = TEMPLATE
    if profile == 'ode-law-discovery':
        template = tmp_path / 'ode.research.toml'
        template.write_text(TEMPLATE.read_text().replace(
            'python_argv = ["/usr/local/bin/python", "-B", "-u"]',
            'python_argv = ["/usr/bin/python3", "-B", "-u"]'))
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path / 'logs', config_template=template,
        model_name='gpt-6.1-sol', task_profile=profile)
    agent.binding = dict(container_id='a' * 64, docker_argv=['docker'], environment={}, user='0')
    payloads = {path: ('confirmed ' + path + '\n').encode() for path in contract['outputs']}
    content = (_tar_bytes([((path.removeprefix('/app/') if readable else Path(path).name), payload)
        for path, payload in payloads.items()])
        if len(payloads) > 1 else next(iter(payloads.values())))
    downloads, uploads, commands = [], [], []
    class Environment:
        async def download_file(self, original, local):
            # No directory download, guessed input or private file is available.
            assert original in contract['public']
            downloads.append((original, local.name))
            local.write_bytes(('original ' + original).encode())
        async def upload_file(self, local, original):
            if readable:
                assert original in contract['outputs']
                if len(payloads) > 1:
                    assert local.stat().st_mode & 0o077 == 0
            uploads.append((original, local.read_bytes()))
    async def command(argv, **kwargs):
        commands.append(argv)
        if argv[0] == 'docker':
            assert argv[:7] == ['docker', 'exec', '--user', '0', 'a' * 64, '/bin/sh', '-c']
            if argv[7] == 'mkdir -p -- "$@"':
                assert set(argv[9:]) == {str(Path(path).parent) for path in contract['outputs']}
                assert not uploads
            else:
                assert readable and argv[7] == 'chmod a+r -- "$@"'
                assert argv[9:] == [original for original, _ in uploads]
        else:
            assert argv[1] in {'config-check', 'prepare'}
            config = tomllib.loads(Path(argv[3]).read_text())
            public = Path(config['research']['public_root'])
            assert public.is_dir()
            for path in contract['public']:
                assert (public / Path(path).name).read_bytes() == ('original ' + path).encode()
        return ''
    status = {}
    async def spawn(*args, **kwargs):
        operation = '1' * 64
        selected = agent.private_root / 'delivery' / operation
        selected.mkdir()
        (selected / 'artifact').write_bytes(content)
        reference = dict(path='/exact/retained/candidate', size_bytes=len(content))
        confirmed = dict(operation_id=operation, candidate_id='exact', artifact_ref=reference,
            status='confirmed', cleanup_confirmed=True)
        manifest = {key: confirmed[key] for key in ('operation_id', 'candidate_id', 'artifact_ref')}
        manifest['objects'] = dict(artifact=reference)
        (selected / 'manifest.json').write_text(json.dumps(manifest))
        # A different later artifact must never be chosen by a filesystem guess.
        unrelated = agent.private_root / 'delivery' / ('2' * 64)
        unrelated.mkdir()
        (unrelated / 'artifact').write_bytes(b'not confirmed')
        (agent.private_root / 'host-terminal.json').write_text(json.dumps(dict(
            cleanup_confirmed=True, reason='exited', returncode=0)))
        status.update(closeout=dict(status='delivery_confirmed', last_confirmed=confirmed))
        class Process:
            returncode = 0
            async def wait(self):
                return 0
        return Process()
    async def current(*args, **kwargs):
        return status
    monkeypatch.setattr(entry, '_command', command)
    monkeypatch.setattr(entry.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(agent, '_status', current)
    objective = 'The unchanged original objective.\n'
    asyncio.run(agent.run(objective, Environment(), types.SimpleNamespace()))
    assert downloads == [(path, Path(path).name) for path in contract['public']]
    assert dict(uploads) == payloads
    assert len(uploads) == len(payloads)
    assert (agent.private_root / 'objective.md').read_text() == objective
    assert (agent.private_root / 'navigation.md').read_text() == entry.task_navigation(profile)
    expected_docker = 2 if readable else (1 if len(payloads) > 1 else 0)
    assert sum(argv[0] == 'docker' for argv in commands) == expected_docker
