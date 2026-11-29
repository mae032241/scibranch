"""Container imports publish new workspace files and preserve declaration identity."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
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
    for destination in (existing, existing / 'child.py', existing / 'sub/child.py', work / 'code/linked/new.py'):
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


def _claim(reference='S001'):
    return dict(step=1, attempt=0, submission_ref=reference,
        original=dict(path=f'/original/{reference}/binding.json', size_bytes=10, file_stat=[1, 2, 10, 3]))


def _fail_final_receipt(monkeypatch):
    from scidiscovery.research_loop import atomic_files
    original = atomic_files.publish_bytes
    def publish(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            raise OSError(28, 'injected receipt write failure')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    return original


def test_standalone_receipt_failure_rolls_back_only_its_own_import(import_workspace, monkeypatch):
    from scidiscovery.research_loop import atomic_files
    work, config = import_workspace
    original = _fail_final_receipt(monkeypatch)
    with pytest.raises(OSError, match='injected receipt'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    assert not (work / 'code/source.py').exists()
    assert list((work / 'work').iterdir()) == []
    assert not (Path(config['record_dir']) / 'fetches').exists()
    monkeypatch.setattr(atomic_files, 'publish_bytes', original)
    assert e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py',
        'code/source.py')['status'] == 'fetched'


def test_exact_claim_recovers_import_without_refetch_and_other_claim_cannot_adopt(import_workspace, monkeypatch):
    from scidiscovery.research_loop import atomic_files
    work, config = import_workspace
    transferred = []
    def reader(source, destination, *, timeout_seconds):
        transferred.append(source)
        _reader(source, destination, timeout_seconds=timeout_seconds)
    original = _fail_final_receipt(monkeypatch)
    with e.fetch_claim(_claim()), pytest.raises(OSError, match='injected receipt'):
        e.fetch_container_file(config, _fetch_adapter(reader), '/app/source.py', 'code/source.py')
    destination = work / 'code/source.py'
    assert destination.read_bytes() == b'complete import'
    assert e.recover_container_fetch(config, '/app/source.py', destination, binding=_claim('S002')) is None
    with e.fetch_claim(_claim('S002')), pytest.raises(e.CallerError, match='new ordinary file'):
        e.fetch_container_file(config, _fetch_adapter(reader), '/app/source.py', destination)
    monkeypatch.setattr(atomic_files, 'publish_bytes', original)
    recovered, receipt = e.recover_container_fetch(config, '/app/source.py', destination,
        binding=_claim(), allow_publish=False)
    assert recovered['path'] == 'code/source.py'
    assert recovered['sha256'] == hashlib.sha256(b'complete import').hexdigest()
    assert json.loads(receipt.read_bytes())['path'] == str(destination)
    assert transferred == ['/app/source.py']
    assert list((work / 'work').iterdir()) == []


def test_ready_import_requires_publish_permission_and_keeps_original_sequence(import_workspace, monkeypatch):
    work, config = import_workspace
    complete = e._complete_container_fetch
    def crash(*args, **kwargs):
        raise OSError('crash after ready original')
    monkeypatch.setattr(e, '_complete_container_fetch', crash)
    with e.fetch_claim(_claim()), pytest.raises(OSError, match='crash after ready'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    monkeypatch.setattr(e, '_complete_container_fetch', complete)
    assert not (work / 'code/source.py').exists()
    assert e.recover_container_fetch(config, '/app/source.py', 'code/source.py',
        binding=_claim(), allow_publish=False) is None
    # An unrelated import can finish while the first claim remains prepared.
    with e.fetch_claim(_claim('S002')):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/other.py', 'code/other.py')
    recovered, receipt = e.recover_container_fetch(config, '/app/source.py', 'code/source.py', binding=_claim())
    assert recovered['status'] == 'fetched'
    assert receipt.name == '0002.json'
    assert json.loads(receipt.with_name('0001.json').read_bytes())['source'] == '/app/other.py'
    assert list((work / 'work').iterdir()) == []


@pytest.mark.parametrize('replacement', [b'changed bytes', b'complete import'])
def test_pending_import_never_adopts_a_replaced_destination(import_workspace, monkeypatch, replacement):
    from scidiscovery.research_loop import atomic_files
    work, config = import_workspace
    original = _fail_final_receipt(monkeypatch)
    with e.fetch_claim(_claim()), pytest.raises(OSError):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    destination = work / 'code/source.py'
    destination.unlink()
    destination.write_bytes(replacement)
    generation = destination.stat().st_ino
    monkeypatch.setattr(atomic_files, 'publish_bytes', original)
    with pytest.raises(e.IntegrityError, match='changed'):
        e.recover_container_fetch(config, '/app/source.py', destination, binding=_claim())
    assert destination.read_bytes() == replacement
    assert destination.stat().st_ino == generation
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_completed_fetch_recovery_preserves_history_after_author_edits_or_removal(import_workspace):
    work, config = import_workspace
    with e.fetch_claim(_claim()):
        expected = e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    destination = work / 'code/source.py'
    destination.write_bytes(b'author changes')
    recovered, receipt = e.recover_container_fetch(config, '/app/source.py', destination, binding=_claim())
    assert recovered == expected
    assert destination.read_bytes() == b'author changes'
    destination.unlink()
    again, original_receipt = e.recover_container_fetch(config, '/app/source.py', destination,
        binding=_claim(), allow_publish=False)
    assert again == expected
    assert original_receipt == receipt
    assert not destination.exists()


def _hard_stopped_standalone_import(work, config):
    """Build the exact persisted state after link, without Python rollback."""
    from scidiscovery.research_loop import atomic_files
    staged = work / 'work/.scid-fetch-hard-stop/file'
    staged.parent.mkdir()
    staged.write_bytes(b'complete import')
    destination = work / 'code/source.py'
    ready = dict(version=1, scope=config['scope'], claim=None, staged_path=str(staged),
        source='/app/source.py', path=str(destination), size_bytes=15,
        sha256=hashlib.sha256(b'complete import').hexdigest(), file_stat=e.proof(staged)['file_stat'])
    ready_path = e._fetch_ready_path(e.Records(config), None)
    atomic_files.publish_bytes(ready_path, e.encoded(ready), mode=0o400)
    os.link(staged, destination)
    return staged, destination


def test_standalone_hard_stop_reconciles_only_installed_original_without_container_io(import_workspace):
    work, config = import_workspace
    staged, destination = _hard_stopped_standalone_import(work, config)
    generation = destination.stat().st_ino
    def no_transfer(*args, **kwargs):
        raise AssertionError('hard-stop recovery must not contact the container')
    adapter = SimpleNamespace(fetch_file=no_transfer)
    result = e.fetch_container_file(config, adapter, '/app/source.py', destination)
    assert result['status'] == 'fetched'
    assert result['sha256'] == hashlib.sha256(b'complete import').hexdigest()
    assert destination.stat().st_ino == generation
    assert destination.read_bytes() == b'complete import'
    assert not staged.parent.exists()
    receipt = Path(config['record_dir']) / 'fetches/0001.json'
    assert json.loads(receipt.read_bytes())['path'] == str(destination)
    # Sealed imports keep the ordinary repeat refusal, even with equal bytes.
    with pytest.raises(e.CallerError, match='new ordinary file'):
        e.fetch_container_file(config, adapter, '/app/source.py', destination)


@pytest.mark.parametrize('change', ['edited', 'replaced', 'same_generation_bytes', 'different_source', 'bridge_claim'])
def test_standalone_hard_stop_recovery_never_adopts_changed_or_different_original(import_workspace, change):
    work, config = import_workspace
    _, destination = _hard_stopped_standalone_import(work, config)
    if change == 'edited':
        destination.write_bytes(b'author changes')
    elif change == 'replaced':
        destination.unlink()
        destination.write_bytes(b'complete import')
    elif change == 'same_generation_bytes':
        before = destination.stat()
        destination.write_bytes(b'altered import!')
        os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
    expected = destination.read_bytes()
    generation = destination.stat().st_ino
    source = '/app/other.py' if change == 'different_source' else '/app/source.py'
    def no_transfer(*args, **kwargs):
        raise AssertionError('an existing destination must not trigger a new transfer')
    adapter = SimpleNamespace(fetch_file=no_transfer)
    if change == 'bridge_claim':
        with e.fetch_claim(_claim()), pytest.raises(e.CallerError, match='new ordinary file'):
            e.fetch_container_file(config, adapter, source, destination)
    elif change == 'same_generation_bytes':
        with pytest.raises(e.IntegrityError, match='changed'):
            e.fetch_container_file(config, adapter, source, destination)
    else:
        with pytest.raises(e.CallerError, match='new ordinary file'):
            e.fetch_container_file(config, adapter, source, destination)
    assert destination.read_bytes() == expected
    assert destination.stat().st_ino == generation
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_fetch_nonempty_staging_dir_preserves_caller_error_exit_code(import_workspace, monkeypatch, capsys):
    from docker_execution.docker_backend import FileMissing
    work, config = import_workspace
    config_path = work / 'fetch-config.json'
    config_path.write_text(json.dumps(config), encoding='utf-8')

    def failing_fetch(source, destination):
        staged = Path(destination)
        (staged.parent / 'stray.tmp').write_bytes(b'leftover')
        raise FileMissing('absent')

    adapter = SimpleNamespace(fetch_file=failing_fetch)
    with pytest.raises(e.CallerError, match='does not exist'):
        e.fetch_container_file(config, adapter, '/app/missing.py', work / 'code/out.py')
    assert not (work / 'code/out.py').exists()
    assert not (Path(config['record_dir']) / 'fetches').exists()

    monkeypatch.setattr(e, 'load', lambda cfg, path=None: adapter)
    code = e.main(['--config', str(config_path), 'fetch', '--source', '/app/missing.py', '--to', str(work / 'code/out.py')])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload['status'] == 'caller_error'
    assert not (work / 'code/out.py').exists()
    assert not (Path(config['record_dir']) / 'fetches').exists()


def test_anonymous_fetch_rollback_cleans_ready_original_and_preserves_error_on_concurrent_edit(
        import_workspace, monkeypatch):
    from scidiscovery.research_loop import atomic_files
    work, config = import_workspace
    original = _fail_final_receipt(monkeypatch)
    with pytest.raises(OSError, match='injected receipt'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    assert not (work / 'code/source.py').exists()
    assert list((Path(config['record_dir']) / 'fetch-ready').iterdir()) == []
    assert list((work / 'work').iterdir()) == []

    # If destination was concurrently edited before rollback runs, preserve both
    # the edited file and the original receipt write exception.
    destination = work / 'code/concurrent.py'
    def fail_after_concurrent_edit(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            destination.write_bytes(b'concurrent author edit')
            raise OSError(28, 'injected receipt write failure')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_after_concurrent_edit)
    with pytest.raises(OSError, match='injected receipt'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', destination)
    assert destination.read_bytes() == b'concurrent author edit'
    assert not (Path(config['record_dir']) / 'fetches').exists()
    assert list((work / 'work').iterdir()) == []


def test_recover_container_fetch_read_only_avoids_write_locks_and_side_effects(import_workspace, monkeypatch):
    from scidiscovery.research_loop import contracts as c
    work, config = import_workspace
    _fail_final_receipt(monkeypatch)
    with e.fetch_claim(_claim()), pytest.raises(OSError, match='injected receipt'):
        e.fetch_container_file(config, _fetch_adapter(_reader), '/app/source.py', 'code/source.py')
    staged_dirs = [path for path in (work / 'work').iterdir() if path.name.startswith('.scid-fetch-')]
    assert len(staged_dirs) == 1

    def forbidden(*args, **kwargs):
        raise AssertionError('read_only fetch recovery must not acquire write locks or mutate state')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        recovered = e.recover_container_fetch(config, '/app/source.py', 'code/source.py',
            binding=_claim(), allow_publish=False, read_only=True)
    assert recovered is not None
    result, reference = recovered
    assert result['status'] == 'fetched' and result['path'] == 'code/source.py'
    assert reference.parent.name == 'fetch-ready'
    assert not (Path(config['record_dir']) / 'fetches').exists()
    assert staged_dirs[0].exists()
