"""Container imports publish new workspace files and preserve declaration identity."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from docker_execution.docker_backend import DockerBackend, FileChanged
from docker_execution.experiments import DockerExecution
from scidiscovery.research_loop import experiment_client, experiments as e
from scidiscovery.research_loop import local_experiments, protocol, worker_execution_bridge as bridge
from scidiscovery.research_loop.local_experiments import LocalExecution


@pytest.fixture
def import_workspace(tmp_path, monkeypatch):
    work = tmp_path / 'task'
    (work / 'code').mkdir(parents=True)
    (work / 'work').mkdir()
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda config: dict(work=work))
    config = dict(record_dir=str(tmp_path / 'records'), scope=dict(
        step=1, role='W', handoff_protocol=protocol.CURRENT, mechanism_ref=None,
        job_ref=dict(path=str(tmp_path / 'jobs/001.json')),
        execution_key=dict(path=str(tmp_path / 'native-evidence/001/native-intent.json')),
    ))
    return work, config


def _fetch_adapter(reader):
    adapter = DockerExecution.__new__(DockerExecution)
    adapter.config = dict(collection_seconds=5)
    adapter.backend = SimpleNamespace(read_container_file=reader)
    return adapter


def _reader(source, destination, *, timeout_seconds):
    destination.write_bytes(b'complete import')
    destination.chmod(0o644)


@pytest.mark.parametrize('relative', [
    'inputs/secret', 'artifacts/model', 'work/budget-status.json',
    'work/retained-experiments/source.py', 'work/.task-bin/exp',
    'code', 'work/imports', '../outside.py',
])
def test_fetch_direct_cli_owner_rejects_protected_paths(import_workspace, relative):
    work, config = import_workspace
    called = []
    adapter = SimpleNamespace(fetch_file=lambda *args: called.append(args))
    with pytest.raises(e.CallerError, match='new ordinary file'):
        e.fetch_container_file(config, adapter, '/app/source.py', work / relative)
    assert called == []
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_fetch_rejects_existing_file_and_symlink_parent(import_workspace, tmp_path):
    work, config = import_workspace
    existing = work / 'code/existing.py'
    existing.write_bytes(b'original')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (work / 'code/linked').symlink_to(outside, target_is_directory=True)
    adapter = _fetch_adapter(_reader)
    for destination in (existing, work / 'code/linked/new.py'):
        with pytest.raises(e.CallerError):
            e.fetch_container_file(config, adapter, '/app/source.py', destination)
    assert existing.read_bytes() == b'original'
    assert not (outside / 'new.py').exists()
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_fetch_bridge_uses_same_import_boundary(import_workspace):
    work, _ = import_workspace
    with pytest.raises(e.CallerError, match='new ordinary file'):
        bridge._arguments(['fetch', '--source', '/app/source.py', '--to', 'work/budget-status.json'], work)
    accepted = bridge._arguments(['fetch', '--source', '/app/source.py', '--to', 'work/imports/source.py'], work)
    assert accepted[-1] == str(work / 'work/imports/source.py')


def test_fetch_requires_bound_workspace(import_workspace, monkeypatch):
    _, config = import_workspace
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda config: dict(work=None))
    with pytest.raises(e.CallerError, match='assigned task workspace'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')


def test_fetch_success_records_hash_and_preserves_previous_import(import_workspace):
    work, config = import_workspace
    adapter = _fetch_adapter(_reader)
    result = e.fetch_container_file(config, adapter, '/app/source.py', 'work/imports/source.py')
    destination = work / 'work/imports/source.py'
    assert destination.read_bytes() == b'complete import'
    assert destination.stat().st_mode & 0o200
    assert result['path'] == 'work/imports/source.py'
    assert result['sha256'] == hashlib.sha256(b'complete import').hexdigest()
    receipt = Path(config['record_dir']) / 'fetches/0001.json'
    assert json.loads(receipt.read_bytes())['path'] == str(destination)
    with pytest.raises(e.CallerError):
        e.fetch_container_file(config, adapter, '/app/other.py', destination)
    assert not receipt.with_name('0002.json').exists()


def test_failed_transfer_publishes_neither_file_nor_receipt(import_workspace):
    work, config = import_workspace
    def incomplete(source, destination, *, timeout_seconds):
        destination.write_bytes(b'partial')
        raise FileChanged('changed source')
    with pytest.raises(e.CallerError, match='no import receipt'):
        e.fetch_container_file(config, _fetch_adapter(incomplete), '/app/source.py', 'code/source.py')
    assert not (work / 'code/source.py').exists()
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_fetch_hash_uses_transfer_deadline(import_workspace, monkeypatch):
    work, config = import_workspace
    class Deadline:
        def __init__(self, seconds):
            self.calls = 0
        def remaining_seconds(self):
            self.calls += 1
            if self.calls > 1:
                raise TimeoutError('hash deadline')
            return 5
    monkeypatch.setattr(local_experiments.storage, 'Deadline', Deadline)
    with pytest.raises(e.CallerError, match='hash deadline'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    assert not (work / 'code/source.py').exists()
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_backend_concurrent_fetches_never_replace_a_completed_file(tmp_path):
    backend = DockerBackend(dict(container_id='a' * 64, container_root='/tmp/scid',
        docker_argv=['docker'], python_argv=['/usr/bin/python3'], max_seconds=5))
    backend._inspect = lambda **kwargs: True
    ready = threading.Barrier(2)
    def transfer(command, *, sink, **kwargs):
        sink(b'4\ndata')
        ready.wait(timeout=5)
        return SimpleNamespace(returncode=0)
    backend._run = transfer
    destination = tmp_path / 'source.py'
    def fetch(_):
        try:
            backend.read_container_file('/app/source.py', destination, timeout_seconds=5)
        except FileExistsError:
            return 'exists'
        return 'published'
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(fetch, range(2)))
    assert sorted(outcomes) == ['exists', 'published']
    assert destination.read_bytes() == b'data'
    assert list(tmp_path.iterdir()) == [destination]


def test_standalone_registration_requires_an_output_runtime():
    adapter = LocalExecution.__new__(LocalExecution)
    declaration = dict(version=1, metrics=[], outputs=[dict(path='artifacts/model')],
        candidates=[dict(artifact='artifacts/model')])
    with pytest.raises(e.CallerError, match='--experiment-dir'):
        adapter.acceptance_metadata(None, command_options=dict(result_declaration=declaration))


def test_json_null_is_an_invalid_declaration_even_with_cli_registration(tmp_path):
    (tmp_path / 'result.json').write_text('null')
    declaration = dict(version=1, metrics=[], outputs=[])
    assert LocalExecution.read_result(tmp_path, [], cli_declaration=declaration)['status'] == 'invalid'
    merged, _ = LocalExecution.merge_result_declarations(None, declaration)
    assert merged is None


def test_merge_fills_candidate_label_and_preserves_script_measurement():
    file_value = dict(version=1, metrics=[dict(name='loss', value=0.5)],
        outputs=[dict(path='artifacts/model')], candidates=[dict(artifact='artifacts/model')])
    cli = dict(version=1, metrics=[dict(name='loss', value=1), dict(name='configured', value=2)],
        metric_sources=[dict(name=name, source='cli_declared') for name in ('loss', 'configured')],
        outputs=[dict(path='artifacts/model')],
        candidates=[dict(artifact='artifacts/model', label='Baseline')])
    merged, diagnostics = LocalExecution.merge_result_declarations(file_value, cli)
    assert merged['candidates'][0]['label'] == 'Baseline'
    assert merged['metrics'][0]['value'] == 0.5
    assert merged['metric_sources'] == [dict(name='configured', source='cli_declared')]
    assert diagnostics == [dict(field='cli.metrics[0]', code='cli_metric_conflict')]
    assert 'label' not in file_value['candidates'][0]


def test_fetch_maps_container_errors_to_actionable_caller_errors(import_workspace):
    from docker_execution.docker_backend import FileInvalid, FileMissing
    _, config = import_workspace
    def missing(*args, **kwargs):
        raise FileMissing('absent')
    def invalid(*args, **kwargs):
        raise FileInvalid('not regular')
    with pytest.raises(e.CallerError, match='does not exist'):
        e.fetch_container_file(config, _fetch_adapter(missing), '/app/missing.py', 'code/missing.py')
    with pytest.raises(e.CallerError, match='ordinary regular file'):
        e.fetch_container_file(config, _fetch_adapter(invalid), '/app/dir', 'code/dir_copy')
