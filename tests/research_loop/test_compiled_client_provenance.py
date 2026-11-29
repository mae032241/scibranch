"""Public implementation clients bind exact private packages; no backend execution."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import (
    atomic_files, contracts as c, execution_inputs as inputs, experiments as e, instance_archive,
    submission_ledger, worker_execution_bridge as bridge,
)
from test_history_handoff import finish
from test_native_execution_inputs import chain
from test_submission_ledger_fault_windows import _SimulatedCrash, _bind_attempt, _make_bridge_server, _send


@pytest.fixture
def managed_compilation(chain, monkeypatch):
    root, backend, options, config, config_path, author, aliases = chain
    work = c.workspace(root, 2)
    public = work / 'artifacts/implementation.json'
    private = Path(config['record_dir']).parent / 'implementations/I001'
    package = private / 'package.json'
    server = _make_bridge_server(root, 2, 0, config_path, config)
    arguments = ['compile', '--implementation', str(author), '--scientific-files', str(aliases),
        '--output', str(public)]
    adapter_type = type(e.load(config))
    original_compile = adapter_type.compile_implementation
    compiled = []

    def count_compile(adapter, source, choices, output):
        result = original_compile(adapter, source, choices, output)
        compiled.append(e.proof(Path(output)))
        return result

    monkeypatch.setattr(adapter_type, 'compile_implementation', count_compile)
    return SimpleNamespace(root=root, backend=backend, options=options, config=config, author=author,
        work=work, public=public, private=private, package=package, client=private / 'client.json',
        marker=private / 'publication.json', server=server, arguments=arguments, reference='S001',
        compiled=compiled, ledger=submission_ledger.SubmissionLedger(server.ledger_path))


@pytest.mark.process_e2e
def test_managed_compile_recovers_original_package_before_public_stub(managed_compilation, monkeypatch):
    case = managed_compilation
    public, package, client = case.public, case.package, case.client
    compiled = case.compiled
    interruptions = []
    staged_identity = []

    def interrupt_before_public(staged):
        assert not public.exists()
        assert package.is_file() and client.is_file()
        assert len(compiled) == 1 and compiled[0] == e.proof(package)
        stat = Path(staged).stat()
        staged_identity.append([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns])
        interruptions.append(staged)
        raise _SimulatedCrash('compile interrupted before public stub')

    original_publish = instance_archive._publish

    def stop_publish(source, destination):
        if Path(destination) == public:
            interrupt_before_public(source)
        return original_publish(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(instance_archive, '_publish', stop_publish)
        with pytest.raises(_SimulatedCrash, match='before public stub'):
            _send(case.server, case.reference, case.arguments)

    assert len(interruptions) == 1 and not public.exists()
    original_package = e.proof(package)
    for _ in range(2):
        _, response = _send(case.server, case.reference, case.arguments)
        _assert_original_compilation(case, response)
        assert e.proof(package) == original_package == compiled[0]
    stat = public.stat()
    assert [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns] == staged_identity[0]
    assert stat.st_nlink == 1
    assert not case.backend.prepared and case.backend.submits == 0


def _assert_original_compilation(case, response):
    diagnostic = c.read(case.server.diagnostic)['note'] if case.server.diagnostic.exists() else None
    assert response['code'] == 0, (response, diagnostic)
    assert response['result']['status'] == 'compiled', response
    assert response['result']['path'] == str(case.public.relative_to(case.work))
    assert c.read(case.public) == dict(worker_implementation_version=1, implementation_ref='I001')
    assert len(case.compiled) == 1 and e.proof(case.package) == case.compiled[0]
    assert not (case.private.parent / 'I002').exists()
    assert not case.backend.prepared and case.backend.submits == 0


def _interrupt_compilation(case, monkeypatch, window):
    with monkeypatch.context() as fault:
        if window == 'stub':
            original = instance_archive._publish

            def interrupt(source, destination):
                if Path(destination) == case.public:
                    raise _SimulatedCrash(window)
                return original(source, destination)

            fault.setattr(instance_archive, '_publish', interrupt)
        elif window == 'install':
            original = instance_archive.files.fsync_directory

            def interrupt(path):
                if Path(path) == case.public.parent and case.public.exists():
                    assert case.public.stat().st_nlink == 1
                    raise _SimulatedCrash(window)
                return original(path)

            fault.setattr(instance_archive.files, 'fsync_directory', interrupt)
        elif window == 'marker':
            original = atomic_files.publish_bytes

            def interrupt(path, *args, **kwargs):
                if Path(path) == case.marker:
                    raise _SimulatedCrash(window)
                return original(path, *args, **kwargs)

            fault.setattr(atomic_files, 'publish_bytes', interrupt)
        else:
            assert window == 'completion'
            original = submission_ledger.SubmissionLedger.record_response

            def interrupt(ledger, step, reference, **kwargs):
                if reference == case.reference and kwargs['state'] == 'completed':
                    raise _SimulatedCrash(window)
                return original(ledger, step, reference, **kwargs)

            fault.setattr(submission_ledger.SubmissionLedger, 'record_response', interrupt)
        with pytest.raises(_SimulatedCrash, match=window):
            _send(case.server, case.reference, case.arguments)
    row = case.ledger.get(2, case.reference)
    assert row['staged_file_identity'] is not None and row['expected_sha256']
    assert row['destination_path'] == str(case.public)
    assert case.public.exists() == (window != 'stub')
    assert case.marker.exists() == (window == 'completion')
    assert len(case.compiled) == 1
    return row


def _next_compile_attempt(case):
    job = c.read_job(case.root / 'jobs/002.json')
    _, config, config_path = _bind_attempt(case.root, 2, job, attempt=1,
        executor='tcad_execution:tcad', exec_config=case.options)
    return _make_bridge_server(case.root, 2, 1, config_path, config)


@pytest.mark.process_e2e
@pytest.mark.parametrize('window', ['stub', 'install', 'marker', 'completion'])
@pytest.mark.parametrize('next_attempt', [False, True], ids=['same_attempt', 'cross_attempt'])
def test_managed_compile_recovers_publication_windows(managed_compilation, monkeypatch, window, next_attempt):
    case = managed_compilation
    row = _interrupt_compilation(case, monkeypatch, window)
    original_package = case.package.read_bytes()
    materials, _ = _current_material_inventory(case.root, case.work, c.read(case.root / 'jobs/002.json'))
    sources = {item['source'] for item in materials}
    assert str(Path(row['staged_path'])) not in sources
    assert (str(case.public) in sources) == (window != 'stub')
    if not next_attempt:
        # Observe the interrupted original directly, so response transport does
        # not hide writes behind an otherwise read-only recovery operation.
        paths = [case.package, case.client, case.marker, case.public, Path(row['staged_path']),
            Path(row['staged_path']).parent,
            case.public.parent, case.private, case.server.ledger_path]
        paths += [Path(str(case.server.ledger_path) + suffix) for suffix in ('-wal', '-shm', '-journal')]

        def snapshot():
            result = []
            for path in paths:
                if not path.exists():
                    result.append(None)
                    continue
                stat = path.stat()
                result.append((stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_mtime_ns,
                    path.read_bytes() if path.is_file() else None))
            return result

        before = snapshot()

        def no_write(*args, **kwargs):
            pytest.fail('read-only compile recovery attempted a write')

        with monkeypatch.context() as observation:
            for owner, name in [(c, 'write'), (e, 'write'), (atomic_files, 'publish_bytes'),
                    (os, 'link'), (os, 'unlink'), (instance_archive, '_publish'),
                    (atomic_files, '_sync_directory'), (instance_archive.files, 'fsync_directory'),
                    (submission_ledger.SubmissionLedger, 'record_response')]:
                observation.setattr(owner, name, no_write)
            code, result, _, _ = bridge._resolve_submission_internal(case.ledger, row,
                config=case.config, work=case.work, attempt=0,
                config_sha256=case.server.config_sha256, read_only=True)
        assert (code, result['status']) == ((0, 'compiled') if window == 'completion' else (2, 'unknown'))
        assert snapshot() == before
    if next_attempt:
        server = _next_compile_attempt(case)
        _, response = _send(server, 'S002', ['resume', '--submission-ref', case.reference])
    else:
        _, response = _send(case.server, case.reference, case.arguments)
    _assert_original_compilation(case, response)
    assert case.package.read_bytes() == original_package
    stat = case.public.stat()
    assert [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns] == row['staged_file_identity']
    assert stat.st_nlink == 1
    assert not Path(row['staged_path']).exists() and case.marker.is_file()


@pytest.mark.process_e2e
@pytest.mark.parametrize('subject', ['package_sha', 'client_sha', 'staged_sha', 'staged_inode',
    'public_inode', 'marker_bytes'])
def test_managed_compile_recovery_rejects_changed_originals(managed_compilation, monkeypatch, subject):
    case = managed_compilation
    window = 'completion' if subject in {'public_inode', 'marker_bytes'} else 'stub'
    row = _interrupt_compilation(case, monkeypatch, window)
    path = {'package_sha': case.package, 'client_sha': case.client, 'staged_sha': Path(row['staged_path']),
        'staged_inode': Path(row['staged_path']), 'public_inode': case.public, 'marker_bytes': case.marker}[subject]
    original = path.read_bytes()
    stat = path.stat()
    if subject.endswith('_inode'):
        replacement = path.with_name(path.name + '.replacement')
        replacement.write_bytes(original)
        replacement.chmod(0o400)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(replacement, path)
        assert path.read_bytes() == original and path.stat().st_ino != stat.st_ino
    else:
        # Retain inode, length and mtime: a SHA check must catch this change.
        changed = original[:-1] + bytes([original[-1] ^ 1])
        path.chmod(0o600)
        path.write_bytes(changed)
        path.chmod(0o400)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        current = path.stat()
        assert (current.st_ino, current.st_size, current.st_mtime_ns) == (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    _, response = _send(case.server, case.reference, case.arguments)
    assert response['code'] == 3 and response['result']['status'] == 'integrity_error', response
    assert len(case.compiled) == 1 and not (case.private.parent / 'I002').exists()
    assert not case.backend.prepared and case.backend.submits == 0


@pytest.mark.process_e2e
def test_managed_compile_without_staged_evidence_stays_unknown(managed_compilation, monkeypatch):
    case = managed_compilation
    staged = []

    def before_staged_commit(ledger, step, reference, **kwargs):
        staged.append(Path(kwargs['staged_path']))
        raise _SimulatedCrash('before staged commit')

    with monkeypatch.context() as fault:
        fault.setattr(submission_ledger.SubmissionLedger, 'record_staged_publication', before_staged_commit)
        with pytest.raises(_SimulatedCrash, match='before staged commit'):
            _send(case.server, case.reference, case.arguments)
    row = case.ledger.get(2, case.reference)
    assert row['staged_file_identity'] is None and row['result_ref'] is None
    assert len(staged) == 1 and not case.public.exists()
    assert staged[0].is_file() and staged[0].parent == case.public.parent / c.COMPILE_STAGING_DIRECTORY
    neighbor = case.public.with_name('.scid-compile-neighbor.json')
    neighbor.write_bytes(b'{"ordinary_science":true}\n')
    ordinary_directory = case.public.parent / (c.COMPILE_STAGING_DIRECTORY + '-report')
    ordinary_directory.mkdir()
    report = ordinary_directory / 'report.txt'
    report.write_bytes(b'ordinary report\n')
    materials, _ = _current_material_inventory(case.root, case.work, c.read(case.root / 'jobs/002.json'))
    sources = {row['source'] for row in materials}
    assert str(staged[0]) not in sources
    assert {str(neighbor), str(report)} <= sources
    original_package = case.package.read_bytes()
    for _ in range(2):
        _, response = _send(case.server, case.reference, case.arguments)
        assert response['code'] == 2 and response['result']['status'] == 'unknown', response
    assert len(case.compiled) == 1 and case.package.read_bytes() == original_package
    assert not case.public.exists() and not case.marker.exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('relative', ['code/compiled.json', 'artifacts/.scid-compile-staging/compiled.json',
    'artifacts/nested/.scid-compile-staging/compiled.json'])
def test_managed_compile_rejects_output_outside_artifacts_or_inside_staging(managed_compilation, relative):
    case = managed_compilation
    outside = case.work / relative
    arguments = case.arguments[:-1] + [str(outside)]
    _, response = _send(case.server, case.reference, arguments)
    assert response['code'] == 2 and response['result']['status'] == 'caller_error', response
    assert not outside.exists() and not case.compiled and not case.package.exists()


@pytest.mark.process_e2e
def test_managed_compile_no_replace_rejects_concurrent_destination(managed_compilation, monkeypatch):
    case = managed_compilation
    original_publish = instance_archive._publish
    occupied = b'{"ordinary_science":true}\n'
    original_identity = []

    def concurrent_publish(source, destination):
        if Path(destination) == case.public:
            case.public.write_bytes(occupied)
            original_identity.append(e.proof(case.public))
        return original_publish(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(instance_archive, '_publish', concurrent_publish)
        _, response = _send(case.server, case.reference, case.arguments)
    assert response['code'] != 0
    assert case.public.read_bytes() == occupied and e.proof(case.public) == original_identity[0]
    _, response = _send(case.server, case.reference, case.arguments)
    assert response['code'] == 3 and response['result']['status'] == 'integrity_error', response
    assert case.public.read_bytes() == occupied and e.proof(case.public) == original_identity[0]
    assert len(case.compiled) == 1 and not case.marker.exists()


@pytest.mark.process_e2e
def test_completed_compile_cross_attempt_uses_original_after_source_edit(managed_compilation):
    case = managed_compilation
    _, response = _send(case.server, case.reference, case.arguments)
    _assert_original_compilation(case, response)
    job = c.read(case.root / 'jobs/002.json')
    _, row = _capture_compilation(case.root, case.work, job)
    compiled = inputs.verify_compilation(case.root, row['compiler'], material=row['material'],
        client_binding=row['client_binding'])
    assert compiled['output'] == e.proof(case.package)
    original_package = case.package.read_bytes()
    completed = case.ledger.get(2, case.reference)
    earlier = dict(completed, staged_path=str(case.public.parent / '.scid-compile-retired'))
    os.link(case.public, case.work / 'work/retained-client.json')
    assert e.recover_staged_publication(case.config, earlier, read_only=True) == completed['result_ref']['response']
    source = c.read(case.author)
    source['files'][0]['content'] = 'Solve { Coupled { Poisson } }\n'
    c.write(case.author, source)
    server = _next_compile_attempt(case)
    _, response = _send(server, 'S002', ['resume', '--submission-ref', case.reference])
    _assert_original_compilation(case, response)
    assert case.package.read_bytes() == original_package


@pytest.mark.process_e2e
def test_managed_compile_syncs_staged_intent_and_public_rename_in_order(managed_compilation, monkeypatch):
    case = managed_compilation
    events = []
    staged = []
    original_fsync = os.fsync
    original_staged = submission_ledger.SubmissionLedger.record_staged_publication
    original_publish = instance_archive._publish
    original_marker = atomic_files.publish_bytes
    original_response = submission_ledger.SubmissionLedger.record_response

    def synced(fd):
        result = original_fsync(fd)
        stat = os.fstat(fd)
        events.append(('fsync', stat.st_dev, stat.st_ino))
        return result

    def persist_staged(ledger, step, reference, **kwargs):
        path = Path(kwargs['staged_path'])
        stat, parent_stat = path.stat(), path.parent.stat()
        output_parent_stat = case.public.parent.stat()
        assert path.parent == case.public.parent / c.COMPILE_STAGING_DIRECTORY
        assert stat.st_mode & 0o777 == 0o400
        assert stat.st_nlink == 1
        assert kwargs['staged_file_identity'] == [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
        assert ('fsync', stat.st_dev, stat.st_ino) in events
        assert ('fsync', parent_stat.st_dev, parent_stat.st_ino) in events
        assert ('fsync', output_parent_stat.st_dev, output_parent_stat.st_ino) in events
        result = original_staged(ledger, step, reference, **kwargs)
        staged.append(path)
        events.append(('staged',))
        return result

    def published(source, destination):
        if Path(destination) == case.public:
            assert ('staged',) in events and Path(source) == staged[0]
            events.append(('install',))
            result = original_publish(source, destination)
            assert not Path(source).exists() and case.public.stat().st_nlink == 1
            events.append(('published',))
            return result
        return original_publish(source, destination)

    def marked(path, *args, **kwargs):
        if Path(path) == case.marker:
            after_install = events[events.index(('install',)) + 1:]
            for parent in (case.public.parent, staged[0].parent):
                stat = parent.stat()
                assert ('fsync', stat.st_dev, stat.st_ino) in after_install
            assert not staged[0].exists() and case.public.stat().st_nlink == 1
            events.append(('marker',))
        return original_marker(path, *args, **kwargs)

    def completed(ledger, step, reference, **kwargs):
        if reference == case.reference and kwargs['state'] == 'completed':
            assert case.marker.is_file() and ('marker',) in events
            events.append(('completed',))
        return original_response(ledger, step, reference, **kwargs)

    monkeypatch.setattr(os, 'fsync', synced)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_staged_publication', persist_staged)
    monkeypatch.setattr(instance_archive, '_publish', published)
    monkeypatch.setattr(atomic_files, 'publish_bytes', marked)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_response', completed)
    _, response = _send(case.server, case.reference, case.arguments)
    _assert_original_compilation(case, response)
    assert events.index(('staged',)) < events.index(('install',)) < events.index(('published',)) < events.index(('marker',)) < events.index(('completed',))


def _current_material_inventory(root, work, job):
    # Acceptance is not under test here: supply the stopped node's observed inventory.
    record = c.host_record(work)
    intent = c.read(record / 'native-intent.json') if (record / 'native-intent.json').exists() else None
    inventory = c.CurrentInventory(root, job, record, 0, [], {}, policy={}, native_intent=intent)
    inventory.materials, inventory.mutable_materials = c._material_inventory(root, 2, inventory=inventory)
    return inventory.materials, inventory


def _capture_compilation(root, work, job):
    _, inventory = _current_material_inventory(root, work, job)
    materials = c.collect_materials(root, 2, inventory=inventory)
    rows = inputs.capture(root, job, materials)
    assert len(rows) == 1
    return materials, rows[0]


@pytest.fixture
def compiled_client(chain):
    root, backend, _, config, _, author, aliases = chain
    work = c.workspace(root, 2)
    public = work / 'artifacts/implementation.json'
    result = e.compile_implementation(config, e.load(config), author, c.read(aliases), public)
    assert result['status'] == 'compiled' and not backend.prepared and not backend.submits
    job = c.read(root / 'jobs/002.json')
    materials, row = _capture_compilation(root, work, job)
    return root, config, public, job, materials, row


def test_compiled_scientific_client_seals_separate_exact_private_package(compiled_client):
    root, config, public, _, _, row = compiled_client
    stub = c.read(public)
    assert stub == dict(worker_implementation_version=1, implementation_ref='I001')
    value = inputs.verify_compilation(root, row['compiler'], material=row['material'], client_binding=row['client_binding'])
    expected = Path(config['record_dir']).parent / 'implementations/I001/package.json'
    assert value['output'] == e.proof(expected)
    assert value['output']['path'] != row['material']['source']
    assert c.read(expected)['schema_version'] == 3
    finish(root, 2, 'W', [1])
    seal = c.read(c.host_record(c.workspace(root, 2)) / 'result-identity.json')
    assert seal['compiled_implementations'] == [row]
    assert inputs.compiled_payload(root, row['material']) == value['output']
    assert c.read(public) == stub


@pytest.mark.parametrize('subject', ['client_bytes', 'package_bytes', 'binding_package', 'binding_public_path', 'binding_client'])
def test_compiler_rejects_changed_client_package_or_private_binding(compiled_client, subject):
    root, _, public, job, materials, row = compiled_client
    value = inputs.verify_compilation(root, row['compiler'], material=row['material'], client_binding=row['client_binding'])
    binding_path = root / row['client_binding']['path']
    if subject == 'client_bytes':
        public.chmod(0o600)
        c.write(public, dict(worker_implementation_version=1, implementation_ref='I002'))
    elif subject == 'package_bytes':
        path = Path(value['output']['path'])
        path.chmod(0o600)
        path.write_bytes(path.read_bytes() + b' ')
    else:
        binding = c.read(binding_path)
        if subject == 'binding_package':
            binding['package']['path'] = str(public.with_name('unapproved-package.json'))
        elif subject == 'binding_public_path':
            binding['public_path'] = str(public.with_name('unrelated.json'))
        else:
            binding['client']['implementation_ref'] = 'I002'
        binding_path.chmod(0o600)
        c.write(binding_path, binding)
    with pytest.raises(inputs.q.IntegrityError):
        inputs.verify_compilation(root, row['compiler'], material=row['material'], client_binding=row['client_binding'])
    with pytest.raises(inputs.q.IntegrityError):
        inputs.capture(root, job, materials)


def test_client_binding_proof_is_mandatory_and_same_bytes_do_not_select_another_material(compiled_client):
    root, _, public, _, _, row = compiled_client
    with pytest.raises(inputs.q.IntegrityError, match='sealed original'):
        inputs.verify_compilation(root, row['compiler'], material=row['material'])
    copied = public.with_name('same-bytes.json')
    copied.write_bytes(public.read_bytes())
    wrong = dict(row['material'], source=str(copied))
    with pytest.raises(inputs.q.IntegrityError, match='exact scientific material'):
        inputs.verify_compilation(root, row['compiler'], material=wrong, client_binding=row['client_binding'])


def test_generic_payload_fallback_still_checks_exact_material_bytes(tmp_path):
    path = tmp_path / 'ordinary-package.json'
    path.write_bytes(b'{"schema_version":2,"scientific_payload":true}')
    identity = c.file_ref(path)
    material = dict(source=str(path), size_bytes=identity['size_bytes'])
    assert inputs.compiled_payload(tmp_path, material) == identity
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(inputs.q.IntegrityError, match='exact source'):
        inputs.compiled_payload(tmp_path, material)
