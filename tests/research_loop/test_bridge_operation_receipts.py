"""Cached CLI acknowledgements retain their own immutable operation originals via SQLite ledger."""
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from execution_fixtures import execution_registry
from test_cli_one_line_registration import _w_config
from scidiscovery.research_loop import contracts as c, experiment_client, experiments as e, submission_ledger
from scidiscovery.research_loop import worker_execution_bridge as bridge


_read_submission_configuration = bridge._submission_configuration
_fixture_configurations = {}


def _server(tmp_path, monkeypatch):
    work, config, config_path = _w_config(tmp_path)
    config['native_attempt'] = dict(number=0)
    record = tmp_path / 'host-record'
    record.mkdir()
    directory = work / 'work/experiment'
    directory.mkdir()
    ledger_file = submission_ledger.ledger_path(tmp_path)
    server = SimpleNamespace(
        root=tmp_path,
        configuration=config,
        config_path=config_path,
        work=work,
        record=record,
        ledger_path=ledger_file,
        ledger=submission_ledger.SubmissionLedger(ledger_file),
        directory=directory,
        client=dict(step=1, attempt=0),
        environment={},
        stop=threading.Event(),
        launch=lambda *args: None,
        diagnostic_clean=lambda value, limit: value,
    )
    saved_attempts = set()
    monkeypatch.setitem(_fixture_configurations, config['record_dir'], (server.root, saved_attempts))

    def configuration(_):
        attempt = server.configuration['native_attempt']['number']
        if attempt not in saved_attempts:
            original = (server.root / 'host-runtime/experiment-control/001/interfaces'
                / f'{attempt:03d}.json')
            original.parent.mkdir(parents=True, exist_ok=True)
            c.write(original, server.configuration)
            saved_attempts.add(attempt)
        return server.configuration

    def submission_configuration(config, row):
        # Dispatch stays standalone; original-attempt acquisition uses the real
        # managed path and the unmodified identity/digest checks.
        root, acquired = _fixture_configurations[config['record_dir']]
        if (row['original_attempt'] not in acquired
                and row['original_attempt'] == config['native_attempt']['number']):
            # Hand-built same-attempt rows retain this fixture's standalone
            # contract; an acquired original is always required thereafter.
            return _read_submission_configuration(config, row)
        with monkeypatch.context() as originals:
            originals.setattr(experiment_client, 'root_for_configuration',
                lambda *args, **kwargs: root)
            return _read_submission_configuration(config, row)

    monkeypatch.setattr(bridge, '_configuration', configuration)
    monkeypatch.setattr(bridge, '_submission_configuration', submission_configuration)
    monkeypatch.setattr(bridge, '_bridge_deadline', lambda *args: None)
    monkeypatch.setattr(experiment_client, 'root_for_configuration', lambda *args, **kwargs: None)
    monkeypatch.setattr(bridge, '_response_calls', lambda *args: [])
    monkeypatch.setattr(bridge, '_publish_diagnostic', lambda *args: None)
    return server


def _switch_attempt(server, attempt):
    server.client['attempt'] = attempt
    server.configuration = deepcopy(server.configuration)
    server.configuration['native_attempt']['number'] = attempt
    server.config_sha256 = submission_ledger.canonical_sha256(server.configuration)


@pytest.mark.parametrize('damage', ['missing', 'changed'])
def test_cross_attempt_recovery_requires_unchanged_original_configuration(
        tmp_path, monkeypatch, execution_registry, damage):
    server = _server(tmp_path, monkeypatch)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Preserve the original attempt'])))
    assert c.read(server.directory / 'response.json')['code'] == 0
    original = server.root / 'host-runtime/experiment-control/001/interfaces/000.json'
    original_bytes = original.read_bytes()
    _switch_attempt(server, 1)
    recovered = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert recovered['result']['recovery']['attempt'] == 0
    assert original.read_bytes() == original_bytes

    if damage == 'missing':
        original.unlink()
    else:
        changed = json.loads(original_bytes)
        changed['max_seconds'] += 1
        original.write_text(json.dumps(changed), encoding='utf-8')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovery must not redispatch'))
    with pytest.raises(e.IntegrityError, match='original configuration'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert original.exists() is (damage != 'missing')


def _sql_exec(ledger_path, sql, params=()):
    conn = sqlite3.connect(str(ledger_path))
    try:
        with conn:
            conn.execute(sql, params)
    finally:
        conn.close()


def _setup_terminal_caller_error_env(server, monkeypatch):
    from scidiscovery.research_loop import execution, public_output
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])


def _install_register_call(server, monkeypatch, *, call_id='original', existing=False):
    directory = Path(server.configuration['record_dir']) / 'calls' / call_id
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / 'source.py'
    script.write_text('print("original")\n', encoding='utf-8')
    output = directory / 'model.bin'
    output.write_bytes(b'model')
    scope = server.configuration['scope']
    declaration = dict(artifact='artifacts/model.bin')
    accepted = dict(
        call_id=call_id,
        scope=scope,
        script=e.proof(script),
        interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL),
        snapshot_files=[],
    )
    completed = dict(
        call_id=call_id,
        scope=scope,
        status='known_success',
        outputs=[dict(e.proof(output), name='model.bin')],
        result=dict(
            status='available',
            metrics=[],
            outputs=[dict(path='artifacts/model.bin')],
            candidates=[declaration] if existing else [],
        ),
    )
    c.write(directory / 'accepted.json', accepted)
    c.write(directory / 'completed.json', completed)

    class StubRecords:
        def __init__(self, config):
            self.root = Path(config['record_dir'])
        def calls(self):
            return [directory]
        def lease(self):
            return nullcontext()
        def directory(self, call):
            assert call == call_id
            return directory
        def accepted(self, call):
            assert call == call_id
            return accepted
        def external(self, call):
            return None

    monkeypatch.setattr(e, 'Records', StubRecords)
    monkeypatch.setattr(e, '_require_new_execution', lambda *args, **kwargs: None)
    return directory


def _make_fetch_adapter(payload=b'imported code', *, transfers=None):
    def fetch_file(source, target):
        if transfers is not None:
            transfers.append(source)
        target.write_bytes(payload)
        return dict(
            source=source,
            path=str(target),
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
    return SimpleNamespace(fetch_file=fetch_file)


@pytest.mark.parametrize('command,variant,status,damage', [
    ('register', 'completed', 'registered', 'same_size_changed'),
    ('register', 'sidecar', 'registered', 'same_size_changed'),
    ('memo', 'memo', 'memo_recorded', 'same_size_changed'),
    ('fetch', 'fetch', 'fetched', 'same_size_changed'),
    ('research-declare', 'research', 'research_declared', 'same_size_changed'),
    ('register', 'completed', 'registered', 'missing'),
    ('register', 'sidecar', 'registered', 'result_ref_null'),
    ('memo', 'memo', 'memo_recorded', 'result_ref_malformed'),
])
def test_handle_and_resume_verify_operation_original_without_reexecution(
        tmp_path, monkeypatch, execution_registry, command, variant, status, damage):
    server = _server(tmp_path, monkeypatch)
    records_root = Path(server.configuration['record_dir'])
    if command == 'register':
        call_dir = _install_register_call(server, monkeypatch, existing=(variant == 'completed'))
        arguments = ['register', '--call-id', 'original', '--artifact', 'artifacts/model.bin']
        original = call_dir / ('completed.json' if variant == 'completed' else 'registrations/0001.json')
        needle, replacement = b'model.bin', b'other.bin'
    elif command == 'memo':
        arguments = ['memo', '--kind', 'finding', '--text', 'Exact immutable memo', '--ref', 'artifacts/result.txt']
        original = records_root / 'memos/M001.json'
        needle, replacement = b'Exact immutable memo', b'Other immutable memo'
    elif command == 'fetch':
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        monkeypatch.setattr(e, 'load', lambda config, **kw: _make_fetch_adapter(b'exact fetch bytes'))
        arguments = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
        original = records_root / 'fetches/0001.json'
        needle, replacement = b'/app/model.py', b'/app/other.py'
    else:
        arguments = ['research-declare', '--declare', 'first', '--question', 'Why?']
        original = records_root / 'research/000001.json'
        needle, replacement = b'Why?', b'Who?'

    invocations = []
    real_main = e.main

    def counting_main(argv):
        invocations.append(argv)
        return real_main(argv)

    monkeypatch.setattr(e, 'main', counting_main)
    request = dict(submission_ref='S001', arguments=arguments)
    raw = bridge._encoded(request)
    bridge._handle(server, raw)
    public = c.read(server.directory / 'response.json')
    assert public['code'] == 0 and public['result']['status'] == status
    assert str(original) not in json.dumps(public)
    assert original.exists()

    row = server.ledger.get(1, 'S001', read_only=True)
    assert row is not None
    assert row['state'] == 'completed'
    assert row['result_ref']['kind'] == command
    assert row['response']['status'] == status

    # Same-ref retry and explicit resume never re-execute the operation.
    bridge._handle(server, raw)
    assert c.read(server.directory / 'response.json')['code'] == 0
    recovered = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])['result']
    assert recovered['status'] == status
    if command == 'memo':
        assert recovered['evidence_binding'] == public['result']['evidence_binding'] == 'pending_seal'
    assert len(invocations) == 1

    if damage == 'result_ref_null':
        _sql_exec(server.ledger_path, 'UPDATE submissions SET result_ref = NULL WHERE step = 1 AND submission_ref = ?', ('S001',))
    elif damage == 'result_ref_malformed':
        _sql_exec(server.ledger_path, 'UPDATE submissions SET result_ref = ? WHERE step = 1 AND submission_ref = ?', ('{}', 'S001'))
    elif damage == 'missing':
        original.unlink()
    else:
        before = original.stat()
        raw_original = original.read_bytes()
        assert needle in raw_original and len(needle) == len(replacement)
        mutated = raw_original.replace(needle, replacement, 1)
        assert len(mutated) == len(raw_original)
        original.chmod(0o600)
        original.write_bytes(mutated)
        os.utime(original, ns=(before.st_atime_ns, before.st_mtime_ns))
        original.chmod(0o400)

    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    bridge._handle(server, raw)
    tampered_reply = c.read(server.directory / 'response.json')
    assert tampered_reply['code'] == 3 and tampered_reply['result']['status'] == 'integrity_error'
    assert len(invocations) == 1


def test_register_recovery_accepts_large_original_completed_record(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    directory = _install_register_call(server, monkeypatch, existing=True)
    completed_path = directory / 'completed.json'
    completed = c.read(completed_path)
    completed['result']['metrics'] = [dict(name='loss', value=0.25, unit='x' * e.MAX_BYTES)]
    c.write(completed_path, completed)
    assert completed_path.stat().st_size > e.MAX_BYTES
    raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['register', '--call-id', 'original', '--artifact', 'artifacts/model.bin']))
    bridge._handle(server, raw)
    first = c.read(server.directory / 'response.json')
    assert first['code'] == 0
    assert first['result']['already_registered'] is True
    original = server.ledger.get(1, 'S001')
    original_bytes = completed_path.read_bytes()
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Registration recovery must not redispatch'))
    bridge._handle(server, raw)
    replayed = c.read(server.directory / 'response.json')
    resumed = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    for receipt in (replayed, resumed):
        assert receipt['code'] == 0
        assert receipt['result']['status'] == 'registered'
        assert receipt['result']['already_registered'] is True
    assert server.ledger.get(1, 'S001') == original
    assert completed_path.read_bytes() == original_bytes


def test_submission_conflict_returns_integrity_error_without_mutating_ledger_row(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    orig_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'First statement']))
    bridge._handle(server, orig_raw)
    first = c.read(server.directory / 'response.json')
    assert first['code'] == 0 and first['result']['memo_id'] == 'M001'
    row_before = server.ledger.get(1, 'S001', read_only=True)
    assert row_before is not None

    conflicting_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Conflicting statement']))
    with pytest.raises(submission_ledger.SubmissionConflictError):
        server.ledger.reserve(
            1, 'S001', attempt=0, command='memo',
            request_bytes=conflicting_raw,
            config_sha256=submission_ledger.canonical_sha256(server.configuration),
        )

    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Conflicting submission must not execute'))
    bridge._handle(server, conflicting_raw)
    conflict_reply = c.read(server.directory / 'response.json')
    assert conflict_reply['code'] == 3 and conflict_reply['result']['status'] == 'integrity_error'
    assert server.ledger.get(1, 'S001', read_only=True) == row_before

    # Original request still replays cleanly.
    bridge._handle(server, orig_raw)
    replayed = c.read(server.directory / 'response.json')
    assert replayed['code'] == 0 and replayed['result'] == first['result']


def test_resume_of_resume_keeps_receipt_and_ignores_writable_fetch_destination(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
    monkeypatch.setattr(e, 'load', lambda config, **kw: _make_fetch_adapter(b'initial imported code'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['fetch', '--source', '/app/imported.py', '--to', 'code/imported.py'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'fetched'

    destination = server.work / 'code/imported.py'
    destination.write_text('ordinary W edits after importing', encoding='utf-8')

    _switch_attempt(server, 1)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    s2_reply = c.read(server.directory / 'response.json')
    assert s2_reply['code'] == 0 and s2_reply['result']['status'] == 'fetched'
    assert s2_reply['result']['recovery']['attempt'] == 0

    _switch_attempt(server, 2)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['resume', '--submission-ref', 'S002'])))
    s3_reply = c.read(server.directory / 'response.json')
    assert s3_reply['code'] == 0 and s3_reply['result']['status'] == 'fetched'
    assert s3_reply['result']['recovery'] == dict(
        submission_ref='S001', attempt=0,
        current_attempt_match=False, original_call_bound=False, same_turn_wait=False,
    )
    assert server.ledger.get(1, 'S003', read_only=True)['result_ref'] == dict(
        kind='resume', target_ref='S001', origin_attempt=0,
    )

    receipt = Path(server.configuration['record_dir']) / 'fetches/0001.json'
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S002'])
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S003'])


def test_resume_cycle_guard_and_origin_attempt_tamper_detection(tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    # 1. Self-resume fails closed via cycle detection.
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['resume', '--submission-ref', 'S001'])))
    self_reply = c.read(server.directory / 'response.json')
    assert self_reply['code'] == 3 and self_reply['result']['status'] == 'integrity_error'

    # 2. Mutual resume cycle in ledger fails closed with cycle error.
    cfg_sha = submission_ledger.canonical_sha256(server.configuration)
    for ref, target in [('S010', 'S011'), ('S011', 'S010')]:
        req = dict(submission_ref=ref, arguments=['resume', '--submission-ref', target])
        server.ledger.reserve(1, ref, attempt=0, command='resume',
            request_bytes=bridge._encoded(req), config_sha256=cfg_sha)
        server.ledger.record_response(
            1, ref, state='completed', response_code=0,
            response_json=submission_ledger._dumps_json(dict(status='described')),
            result_ref=dict(kind='resume', target_ref=target, origin_attempt=0),
        )
    with pytest.raises(e.IntegrityError, match='cycle'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S010'])

    # 3. Tampering origin_attempt on a resume hop raises IntegrityError.
    bridge._handle(server, bridge._encoded(dict(submission_ref='S020',
        arguments=['memo', '--kind', 'next', '--text', 'Origin attempt memo'])))
    _switch_attempt(server, 1)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S021',
        arguments=['resume', '--submission-ref', 'S020'])))
    assert c.read(server.directory / 'response.json')['result']['recovery']['attempt'] == 0
    _sql_exec(
        server.ledger_path,
        'UPDATE submissions SET result_ref = ? WHERE step = 1 AND submission_ref = ?',
        (submission_ledger._dumps_json(dict(kind='resume', target_ref='S020', origin_attempt=1)), 'S021'),
    )
    with pytest.raises(e.IntegrityError, match='originating attempt'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S021'])


@pytest.mark.parametrize('base', [True, False])
def test_registration_producer_reports_exact_completed_or_sidecar_original(tmp_path, monkeypatch, base):
    directory = tmp_path / 'calls/original'
    directory.mkdir(parents=True)
    output = directory / 'model.bin'
    output.write_bytes(b'model')
    scope = dict(role='W', step=1)
    declaration = dict(artifact='artifacts/model.bin')
    completed = dict(
        call_id='original', scope=scope, status='known_success',
        outputs=[dict(e.proof(output), name='model.bin')],
        result=dict(
            status='available', metrics=[],
            outputs=[dict(path='artifacts/model.bin')],
            candidates=[declaration] if base else [],
        ),
    )
    c.write(directory / 'completed.json', completed)

    class StubRecords:
        def __init__(self, config):
            self.root = tmp_path
        def calls(self):
            return [directory]
        def lease(self):
            return nullcontext()
        def accepted(self, call):
            return dict(call_id='original', scope=scope,
                interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL))
        def directory(self, call):
            return directory

    monkeypatch.setattr(e, 'Records', StubRecords)
    monkeypatch.setattr(e, '_require_new_execution', lambda *args, **kwargs: None)
    config = dict(scope=scope, record_dir=str(tmp_path))
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(tmp_path))
    cfg_sha = submission_ledger.canonical_sha256(config)

    req1 = dict(submission_ref='S001', arguments=['register', '--call-id', 'original', '--artifact', 'artifacts/model.bin'])
    ledger.reserve(1, 'S001', attempt=0, command='register', request_bytes=bridge._encoded(req1), config_sha256=cfg_sha)
    ctx1 = e.SubmissionLedgerContext(ledger=ledger, step=1, submission_ref='S001', attempt=0)
    with e.submission_ledger_context(ctx1):
        result = e.publish_registration.__wrapped__(config, call_id='original', artifact='artifacts/model.bin')

    req2 = dict(submission_ref='S002', arguments=['register', '--call-id', 'original', '--artifact', 'artifacts/model.bin'])
    ledger.reserve(1, 'S002', attempt=0, command='register', request_bytes=bridge._encoded(req2), config_sha256=cfg_sha)
    ctx2 = e.SubmissionLedgerContext(ledger=ledger, step=1, submission_ref='S002', attempt=0)
    with e.submission_ledger_context(ctx2):
        repeated = e.publish_registration.__wrapped__(config, call_id='original', artifact='artifacts/model.bin')

    expected = directory / ('completed.json' if base else 'registrations/0001.json')
    assert len(ctx1.receipts) == 1 and ctx1.receipts[0][0] == 'register'
    assert ctx1.receipts[0][1]['path'] == str(expected) and ctx1.receipts[0][1]['call_id'] == 'original'
    assert len(ctx2.receipts) == 1 and ctx2.receipts[0][0] == 'register'
    assert ctx2.receipts[0][1]['path'] == str(expected)
    row1 = ledger.get(1, 'S001', read_only=True)
    assert row1['destination_path'] == str(expected) and row1['call_id'] == 'original'
    assert row1['expected_sha256'] == e._file_sha256(expected)
    assert result['candidate_id'] == repeated['candidate_id']
    assert repeated['already_registered'] is True
    assert str(expected) not in json.dumps(result)


def test_memo_and_fetch_producers_report_host_originals(tmp_path, monkeypatch, execution_registry):
    work, config, _ = _w_config(tmp_path)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=work))
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(tmp_path))
    cfg_sha = submission_ledger.canonical_sha256(config)
    adapter = _make_fetch_adapter(b'imported code')

    def reserve_ctx(ref, cmd, args):
        req = dict(submission_ref=ref, arguments=args)
        ledger.reserve(1, ref, attempt=0, command=cmd, request_bytes=bridge._encoded(req), config_sha256=cfg_sha)
        return e.SubmissionLedgerContext(ledger=ledger, step=1, submission_ref=ref, attempt=0)

    ctx1 = reserve_ctx('S001', 'memo', ['memo', '--kind', 'next', '--text', 'Inspect another bounded measurement'])
    with e.submission_ledger_context(ctx1):
        first = e.publish_memo(config, kind='next', text='Inspect another bounded measurement')
    ctx2 = reserve_ctx('S002', 'memo', ['memo', '--kind', 'next', '--text', 'Preserve the unresolved question'])
    with e.submission_ledger_context(ctx2):
        second = e.publish_memo(config, kind='next', text='Preserve the unresolved question')
    ctx3 = reserve_ctx('S003', 'fetch', ['fetch', '--source', '/remote/original.py', '--to', 'code/imported.py'])
    with e.submission_ledger_context(ctx3):
        fetched = e.fetch_container_file(config, adapter, '/remote/original.py', work / 'code/imported.py')

    records = Path(config['record_dir'])
    assert ctx1.receipts[0][0] == 'memo' and ctx1.receipts[0][1]['path'] == str(records / 'memos/M001.json')
    assert ctx2.receipts[0][0] == 'memo' and ctx2.receipts[0][1]['path'] == str(records / 'memos/M002.json')
    assert ctx3.receipts[0][0] == 'fetch' and ctx3.receipts[0][1]['receipt_path'] == str(records / 'fetches/0001.json')
    assert first['memo_id'] == 'M001' and second['memo_id'] == 'M002'
    assert str(records) not in json.dumps([first, second, fetched])
    (work / 'code/imported.py').write_text('later editable working source', encoding='utf-8')
    assert c.read(records / 'fetches/0001.json')['sha256'] == hashlib.sha256(b'imported code').hexdigest()


def test_compile_worker_view_requires_receipt_and_readonly_commands_replay(tmp_path, monkeypatch, execution_registry):
    # 1. worker_view_version == 1 compile returning 'compiled' without a ledger receipt fails closed.
    server = _server(tmp_path / 'wv1', monkeypatch)
    server.configuration['worker_view_version'] = 1
    monkeypatch.setattr(e, 'main', lambda args: (print(json.dumps(dict(status='compiled', path='artifacts/impl.json'))), 0)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=['compile'])))
    failed = c.read(server.directory / 'response.json')
    assert failed['code'] == 3 and failed['result']['status'] == 'integrity_error'

    # 2. Standalone compile (worker_view_version != 1) and describe/capabilities seal as readonly.
    server2 = _server(tmp_path / 'standalone', monkeypatch)
    assert server2.configuration.get('worker_view_version') != 1
    invocations = []

    def stub_main(args):
        invocations.append(args)
        cmd = args[2]
        if cmd == 'compile':
            print(json.dumps(dict(status='compiled', path='standalone.json')))
        else:
            print(json.dumps(dict(status='described')))
        return 0

    monkeypatch.setattr(e, 'main', stub_main)
    for ref, args, expected in [
        ('S001', ['compile'], 'compiled'),
        ('S002', ['describe'], 'described'),
        ('S003', ['capabilities'], 'described'),
    ]:
        raw = bridge._encoded(dict(submission_ref=ref, arguments=args))
        bridge._handle(server2, raw)
        assert c.read(server2.directory / 'response.json')['result']['status'] == expected
        row = server2.ledger.get(1, ref, read_only=True)
        assert row['state'] == 'completed' and row['result_ref'] == dict(kind='readonly')
        bridge._handle(server2, raw)
        assert c.read(server2.directory / 'response.json')['result']['status'] == expected
    assert len(invocations) == 3

    _switch_attempt(server2, 1)
    resumed = bridge._recover_submission(server2, ['resume', '--submission-ref', 'S001'])
    assert resumed['code'] == 0 and resumed['result']['status'] == 'compiled'
    assert resumed['result']['recovery']['attempt'] == 0
    assert resumed['result']['recovery']['current_attempt_match'] is False
    assert 'handoff' not in resumed['result']


@pytest.mark.parametrize('command,status,field', [
    ('memo', 'memo_recorded', 'memo_id'),
    ('fetch', 'fetched', 'path'),
    ('register', 'registered', 'candidate_id'),
    ('research-declare', 'research_declared', 'mechanism_ref'),
])
def test_new_attempt_can_read_completed_metadata_without_a_call_to_reconcile(
        tmp_path, monkeypatch, execution_registry, command, status, field):
    server = _server(tmp_path, monkeypatch)
    records_root = Path(server.configuration['record_dir'])
    if command == 'memo':
        arguments = ['memo', '--kind', 'next', '--text', 'Cross-attempt readable memo']
        receipt = records_root / 'memos/M001.json'
    elif command == 'fetch':
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        monkeypatch.setattr(e, 'load', lambda config, **kw: _make_fetch_adapter(b'imported'))
        arguments = ['fetch', '--source', '/app/imported.py', '--to', 'code/imported.py']
        receipt = records_root / 'fetches/0001.json'
    elif command == 'register':
        call_dir = _install_register_call(server, monkeypatch, existing=False)
        arguments = ['register', '--call-id', 'original', '--artifact', 'artifacts/model.bin']
        receipt = call_dir / 'registrations/0001.json'
    else:
        arguments = ['research-declare', '--declare', 'original', '--question', 'Measure mechanism']
        receipt = records_root / 'research/000001.json'

    executions = []
    real_main = e.main

    def counting_main(args):
        executions.append(args)
        return real_main(args)

    monkeypatch.setattr(e, 'main', counting_main)

    def send(reference, args):
        bridge._handle(server, bridge._encoded(dict(submission_ref=reference, arguments=args)))
        return c.read(server.directory / 'response.json')

    first = send('S001', arguments)
    assert first['code'] == 0 and first['result']['status'] == status
    expected_value = first['result'][field]

    _switch_attempt(server, 1)
    for source, destination in [('S001', 'S002'), ('S002', 'S003')]:
        reply = send(destination, ['resume', '--submission-ref', source])
        assert reply['code'] == 0
        result = reply['result']
        assert (result['status'], result[field]) == (status, expected_value)
        assert result.get('handoff') is None
        assert result['recovery'] == dict(
            submission_ref='S001', attempt=0,
            current_attempt_match=False, original_call_bound=False, same_turn_wait=False,
        )
        assert str(receipt) not in json.dumps(reply)
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S003'])
    assert len(executions) == 1


def test_registered_receipt_stays_complete_without_observation_across_attempts(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    call_dir = _install_register_call(server, monkeypatch, existing=False)
    assert not (call_dir / 'execution-observation.json').exists()
    monkeypatch.setattr(e, '_observation_file_roles', lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(bridge, '_response_calls', lambda *args: [bridge._call_evidence(server.configuration, 'original')])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=[
        'register', '--call-id', 'original', '--artifact', 'artifacts/model.bin'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'registered'

    _switch_attempt(server, 1)
    for source, target in [('S001', 'S002'), ('S002', 'S003')]:
        bridge._handle(server, bridge._encoded(dict(submission_ref=target,
            arguments=['resume', '--submission-ref', source])))
        result = c.read(server.directory / 'response.json')['result']
        assert result['status'] == 'registered' and 'handoff' not in result
        assert result['recovery'] == dict(
            submission_ref='S001', attempt=0,
            current_attempt_match=False, original_call_bound=False, same_turn_wait=False,
        )


@pytest.mark.parametrize('command', ['memo', 'research-declare'])
@pytest.mark.parametrize('crash_point', ['after_link_before_receipt', 'before_seal'])
def test_metadata_commit_recovers_exact_claim_without_reexecution_or_content_dedup(
        tmp_path, monkeypatch, execution_registry, command, crash_point):
    server = _server(tmp_path, monkeypatch)
    arguments = (
        ['memo', '--kind', 'next', '--text', 'Inspect bounded evidence']
        if command == 'memo'
        else ['research-declare', '--declare', 'first', '--question', 'Inspect bounded evidence']
    )

    class Crash(BaseException):
        pass

    raw = bridge._encoded(dict(submission_ref='S001', arguments=arguments))
    if crash_point == 'after_link_before_receipt':
        saved = e.SubmissionLedgerContext.record_receipt
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    else:
        saved = server.ledger.record_response
        monkeypatch.setattr(server.ledger, 'record_response', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        monkeypatch.setattr(server.ledger, 'record_response', saved)

    unsealed = server.ledger.get(1, 'S001', read_only=True)
    assert unsealed is not None and unsealed['state'] == 'dispatched' and unsealed['response'] is None

    original_main = e.main
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovered metadata was redispatched'))
    _switch_attempt(server, 1)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0, reply
    assert reply['result']['status'] == ('memo_recorded' if command == 'memo' else 'research_declared')
    if command == 'memo':
        assert reply['result']['memo_id'] == 'M001'
    else:
        assert reply['result']['research']['revision'] == 1
    assert reply['result']['recovery']['current_attempt_match'] is False
    assert reply['result']['recovery']['original_call_bound'] is False
    assert 'handoff' not in reply['result'] and str(tmp_path) not in json.dumps(reply)
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'

    monkeypatch.setattr(e, 'main', original_main)
    if command == 'memo':
        # A new submission with identical content is a separate authored memo (0 duplicates on S001 recovery).
        bridge._handle(server, bridge._encoded(dict(submission_ref='S003', arguments=arguments)))
        assert c.read(server.directory / 'response.json')['result']['memo_id'] == 'M002'
        assert sorted(p.name for p in (Path(server.configuration['record_dir']) / 'memos').iterdir()) == [
            'M001.json', 'M002.json',
        ]
    else:
        assert c.read(Path(server.configuration['record_dir']) / 'research.json')['revision'] == 1
        assert sorted(p.name for p in (Path(server.configuration['record_dir']) / 'research').iterdir()) == [
            '000001.json',
        ]


@pytest.mark.parametrize('crash_point', ['after_stage_before_receipt', 'before_seal'])
def test_noop_research_declare_at_rev_zero_recovers_before_seal_without_duplicates(
        tmp_path, monkeypatch, execution_registry, crash_point):
    server = _server(tmp_path, monkeypatch)
    noop_file = server.work / 'work/noop.json'
    noop_file.write_text(json.dumps(dict(declarations=[])), encoding='utf-8')
    arguments = ['research-declare', '--research', 'work/noop.json']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=arguments))

    class Crash(BaseException):
        pass

    if crash_point == 'after_stage_before_receipt':
        saved = e.SubmissionLedgerContext.record_receipt
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    else:
        saved = server.ledger.record_response
        monkeypatch.setattr(server.ledger, 'record_response', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        monkeypatch.setattr(server.ledger, 'record_response', saved)

    row = server.ledger.get(1, 'S001', read_only=True)
    assert row is not None and row['state'] == 'dispatched' and row['response'] is None
    assert row['destination_path'] is None and row['staged_file_identity'] is None and row['expected_sha256'] is None
    assert row['result_ref']['noop'] is True and row['result_ref']['revision'] == 0
    assert not (Path(server.configuration['record_dir']) / 'research').exists()

    ro = e.recover_staged_publication(server.configuration, row, read_only=True)
    assert ro is not None and ro['status'] == 'research_declared' and ro['research']['revision'] == 0

    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('No-op research-declare must recover without redispatch'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    resumed = c.read(server.directory / 'response.json')
    assert resumed['code'] == 0 and resumed['result']['status'] == 'research_declared'
    assert resumed['result']['research']['revision'] == 0
    assert not (Path(server.configuration['record_dir']) / 'research').exists()
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'

    # Same-ref retry returns exact same rev 0 result.
    bridge._handle(server, raw)
    retried = c.read(server.directory / 'response.json')
    assert retried['code'] == 0 and retried['result']['research']['revision'] == 0

    # Tampering destination_path onto a no-op row fails closed.
    _sql_exec(
        server.ledger_path,
        'UPDATE submissions SET destination_path = ? WHERE step = 1 AND submission_ref = ?',
        (str(Path(server.configuration['record_dir']) / 'research/000000.json'), 'S001'),
    )
    with pytest.raises(e.IntegrityError, match='unexpected file bindings'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


def test_new_declaration_reconciles_orphan_revision_before_advancing(tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import worker_research
    _, config, _ = _w_config(tmp_path)
    previous = worker_research.initial(config)
    first = worker_research.declare(config, previous, dict(declarations=[
        dict(action='declare', mechanism_ref='w001.first', question='First measurement')]))
    write = c.write

    def fail_head(path, value):
        if Path(path).name == 'research.json':
            raise OSError('Crash before head update')
        return write(path, value)

    monkeypatch.setattr(c, 'write', fail_head)
    with pytest.raises(OSError):
        worker_research.publish(config, previous, first)
    monkeypatch.setattr(c, 'write', write)
    recovered = worker_research.load(config, recover=True)
    second = worker_research.declare(config, recovered, dict(declarations=[
        dict(action='declare', mechanism_ref='w001.second', question='Different measurement')]))
    worker_research.publish(config, recovered, second)
    assert worker_research.load(config)['revision'] == 2
    assert set(second['mechanisms']) == {'w001.first', 'w001.second'}


@pytest.mark.parametrize('damaged', ['package', 'client', 'public'])
def test_compiled_metadata_replay_verifies_originals_across_attempts(tmp_path, monkeypatch, execution_registry, damaged):
    server = _server(tmp_path, monkeypatch)
    server.configuration['worker_view_version'] = 1
    monkeypatch.setattr(experiment_client, 'root_for_configuration', lambda *args, **kwargs: server.root)
    monkeypatch.setattr(c, 'workspace', lambda *args: server.work)
    private = Path(server.configuration['record_dir']).parent / 'implementations/I001'
    private.mkdir(parents=True)
    package = private / 'package.json'
    c.write(package, dict(version=1))
    client = private / 'client.json'
    public = server.work / 'artifacts/implementation.json'
    public.parent.mkdir(parents=True)
    stub = dict(worker_implementation_version=1, implementation_ref='I001')
    c.write(client, dict(client=stub, public_path=str(public), package=e.proof(package)))
    staging = public.parent / c.COMPILE_STAGING_DIRECTORY / '.stub-fixture'
    staging.parent.mkdir()
    c.write(staging, stub)
    staging.chmod(0o400)
    os.link(staging, public)
    staging.unlink()
    originals = dict(package=package, client=client, public=public)
    receipt = private / 'publication.json'
    source = server.work / 'code/source.py'
    source.write_text('implementation source', encoding='utf-8')

    def main(args):
        ctx = e._SUBMISSION_LEDGER_CONTEXT.get()
        assert ctx is not None
        public_result = dict(status='compiled', path='artifacts/implementation.json')
        proofs = {key: e._compiled_publication_proof(path) for key, path in originals.items()}
        reference = dict(kind='compile', path=str(receipt), response=public_result,
            source=str(source), aliases={},
            configuration_sha256=hashlib.sha256(e.encoded(server.configuration)).hexdigest(),
            scope=server.configuration['scope'], record_dir=server.configuration['record_dir'], **proofs)
        ctx.record_staged_publication(source_path=str(source), destination_path=str(public),
            staged_path=str(staging), staged_file_identity=list(proofs['public']['file_stat']),
            expected_sha256=proofs['public']['sha256'], result_ref=reference)
        row = server.ledger.get(1, 'S001', read_only=True)
        assert e._recover_compiled_publication(server.configuration, row) == public_result
        ctx.record_receipt('compile', reference)
        print(json.dumps(public_result))
        return 0

    monkeypatch.setattr(e, 'main', main)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['code'] == 0
    _switch_attempt(server, 1)
    response = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert response['result']['status'] == 'compiled' and 'handoff' not in response['result']
    originals[damaged].unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


@pytest.mark.parametrize('command', ['memo', 'research-declare'])
def test_unpublished_metadata_intent_cannot_adopt_later_identical_operation(
        tmp_path, monkeypatch, execution_registry, command):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    arguments = (
        ['memo', '--kind', 'next', '--text', 'Same authored statement']
        if command == 'memo'
        else ['research-declare', '--declare', 'first', '--question', 'Same authored question']
    )
    target_parent = 'memos' if command == 'memo' else 'research'

    class Crash(BaseException):
        pass

    link = e.os.link

    def crash(source, destination, **kwargs):
        if Path(destination).parent.name == target_parent:
            raise Crash()
        return link(source, destination, **kwargs)

    monkeypatch.setattr(e.os, 'link', crash)
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    monkeypatch.setattr(e.os, 'link', link)

    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=arguments)))
    s2 = c.read(server.directory / 'response.json')['result']
    assert (s2['memo_id'] == 'M001') if command == 'memo' else (s2['research']['revision'] == 1)

    row1 = server.ledger.get(1, 'S001', read_only=True)
    assert row1 is not None and row1['state'] == 'dispatched'
    assert e.recover_staged_publication(server.configuration, row1, read_only=True) is None
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) is None

    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['resume', '--submission-ref', 'S001'])))
    resumed = c.read(server.directory / 'response.json')['result']
    assert resumed['status'] == 'unknown'
    assert resumed['handoff']['reason'] == 'original_submission_incomplete'


def test_read_only_declaration_recovery_preserves_missing_head_and_write_recovery_repairs(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    arguments = ['research-declare', '--declare', 'first', '--question', 'First measurement']

    class Crash(BaseException):
        pass

    write = c.write

    def crash(path, value):
        if Path(path).name == 'research.json':
            raise Crash()
        return write(path, value)

    monkeypatch.setattr(c, 'write', crash)
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    monkeypatch.setattr(c, 'write', write)

    head = Path(server.configuration['record_dir']) / 'research.json'
    assert not head.exists()
    row1 = server.ledger.get(1, 'S001', read_only=True)
    ro = e.recover_staged_publication(server.configuration, row1, read_only=True)
    assert ro is not None and ro['status'] == 'research_declared' and ro['research']['revision'] == 1
    assert not head.exists()

    _switch_attempt(server, 1)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'research_declared'
    assert c.read(head)['revision'] == 1
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003', arguments=[
        'research-declare', '--declare', 'second', '--question', 'Second measurement'])))
    assert c.read(server.directory / 'response.json')['result']['research']['revision'] == 2
    assert c.read(head)['revision'] == 2


@pytest.mark.parametrize('existing', [True, False])
def test_registration_commit_before_ack_recovers_exact_original(tmp_path, monkeypatch, execution_registry, existing):
    server = _server(tmp_path, monkeypatch)
    _install_register_call(server, monkeypatch, existing=existing)

    class Crash(BaseException):
        pass

    saved = e.SubmissionLedgerContext.record_receipt
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=[
            'register', '--call-id', 'original', '--artifact', 'artifacts/model.bin'])))
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'dispatched'

    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Registration was redispatched'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    result = c.read(server.directory / 'response.json')['result']
    assert result['status'] == 'registered' and result['call_id'] == 'original'
    assert result['already_registered'] is existing
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'


@pytest.mark.parametrize('command', ['memo', 'research-declare'])
def test_recovered_partial_metadata_does_not_hide_later_caller_error(tmp_path, monkeypatch, execution_registry, command):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    arguments = (
        ['memo', '--kind', 'next', '--text', 'Inspect original evidence']
        if command == 'memo'
        else ['research-declare', '--declare', 'first', '--question', 'Inspect original evidence']
    )

    class Crash(BaseException):
        pass

    saved = e.SubmissionLedgerContext.record_receipt
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    s1_before = server.ledger.get(1, 'S001', read_only=True)
    assert s1_before['state'] == 'dispatched' and s1_before['submission_seq'] == 1

    def rejected(args):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'
    assert server.ledger.get(1, 'S002', read_only=True)['submission_seq'] == 2

    # Before S001 is sealed, read-only terminal_caller_error resolves S001 without mutating the ledger.
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Correct the selected implementation', arguments=['compile'],
    )
    assert server.ledger.get(1, 'S001', read_only=True) == s1_before

    # Late recovery of S001 via S003 seals S001 at a later updated_at, yet S002 still wins by submission_seq.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Metadata recovery must not redispatch'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['resume', '--submission-ref', 'S001'])))
    s1_after = server.ledger.get(1, 'S001', read_only=True)
    s2_row = server.ledger.get(1, 'S002', read_only=True)
    assert s1_after['state'] == 'completed' and s1_after['updated_at'] >= s2_row['updated_at']
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Correct the selected implementation', arguments=['compile'],
    )


@pytest.mark.parametrize('crash', [False, True])
def test_fetch_resume_recovers_only_original_transfer_after_receipt_write_failure(
        tmp_path, monkeypatch, execution_registry, crash):
    from scidiscovery.research_loop import atomic_files
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
    transfers = []

    class InterruptedPublication(BaseException):
        pass

    adapter = _make_fetch_adapter(b'original', transfers=transfers)

    def main(args):
        purpose = bridge._request_consumption(args[2:])
        try:
            result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
        except OSError:
            print(json.dumps(dict(status='unknown')))
            return 3
        print(json.dumps(result))
        return 0

    monkeypatch.setattr(e, 'main', main)
    publish = atomic_files.publish_bytes

    def fail_receipt(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            if crash:
                raise InterruptedPublication()
            raise OSError('simulated receipt write failure')
        return publish(path, *args, **kwargs)

    args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
    if crash:
        with pytest.raises(InterruptedPublication):
            bridge._handle(server, raw)
        assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'dispatched'
    else:
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json')['result']['status'] == 'unknown'
        assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'unknown'

    destination = server.work / 'code/model.py'
    assert destination.read_bytes() == b'original'
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    _switch_attempt(server, 1)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0 and reply['result']['path'] == 'code/model.py'
    assert reply['result']['recovery']['current_attempt_match'] is False
    assert reply['result']['status'] == 'fetched' and 'handoff' not in reply['result']
    assert str(tmp_path) not in json.dumps(reply)
    assert transfers == ['/app/model.py']
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'


@pytest.mark.process_e2e
@pytest.mark.parametrize('publish', [True, False])
def test_shell_and_chain_uses_worker_cli_registration_result(
        tmp_path, monkeypatch, execution_registry, publish):
    response_calls = bridge._response_calls
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', response_calls)
    errors = []
    monkeypatch.setattr(bridge, '_publish_diagnostic', lambda server, error, ref: errors.append(str(error)))
    server.launch = lambda config, accepted, command, cwd: (command, cwd, None)
    original = {key: value for key, value in server.configuration.items() if key != 'execution_interface'}
    server.configuration.update(e.freeze(original, 'local_execution:command', path=server.config_path))
    server.config_path.write_text(json.dumps(server.configuration))
    script = server.work / 'code/train.py'
    script.write_text(
        "from pathlib import Path\nimport json\nd=Path('artifacts'); d.mkdir(exist_ok=True)\n"
        "(d/'result.json').write_text(json.dumps(dict(version=1, outputs=[], metrics=[dict(name='loss',value=0.25)])))\n"
        + ("(d/'model.bin').write_bytes(b'model')\n" if publish else ""))
    marker = tmp_path / 'after-registration'
    command = ['/bin/bash', '-c', '"$@" && touch "$0"', str(marker),
        sys.executable, '-m', 'scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory', str(server.directory), '--', 'run', '--experiment-dir', 'code',
        '--script', 'code/train.py', '--declare', 'base', '--question', 'Check measured loss',
        '--register', 'artifacts/model.bin', '--candidate-metric', 'loss']
    with subprocess.Popen(command, cwd=server.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            request = server.directory / 'submit.json'
            while not request.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.025)
            if request.exists():
                bridge._handle(server, bridge._read_file(request))
            stdout, stderr = child.communicate(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
    assert child.returncode == (0 if publish else 1), (errors or stderr.decode() or stdout.decode())
    result = json.loads(stdout)
    assert result['returncode'] == 0 and result['execution_status'] == 'known_success'
    assert result['registration']['registered_count'] == int(publish)
    assert marker.exists() is publish


def test_recover_staged_publication_read_only_isolation_and_symlink_and_tamper_guards(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import shared_input_views
    server = _server(tmp_path, monkeypatch)
    arguments = ['memo', '--kind', 'next', '--text', 'Read-only recovery check']

    class Crash(BaseException):
        pass

    saved = e.SubmissionLedgerContext.record_receipt
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)

    memo_path = Path(server.configuration['record_dir']) / 'memos/M001.json'
    assert memo_path.exists()
    row = server.ledger.get(1, 'S001', read_only=True)
    assert row['state'] == 'dispatched'

    def forbidden(*args, **kwargs):
        raise AssertionError('read_only staged recovery must not acquire write locks or mutate state')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(shared_input_views, 'dynamic_root', forbidden)
        readonly.setattr(e.Records, 'admission_lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        recovered = e.recover_staged_publication(server.configuration, row, read_only=True)
    assert recovered is not None and recovered['memo_id'] == 'M001'
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'dispatched'

    # Symlink at the destination memo file (dangling or pointing to a regular file) fails closed.
    memo_bytes = memo_path.read_bytes()
    # Pin the original inode so later replacement is guaranteed to allocate a distinct inode.
    os.link(memo_path, tmp_path / 'pinned-memo-inode')
    memo_path.unlink()
    memo_path.symlink_to(tmp_path / 'dangling-memo.json')
    with pytest.raises(e.IntegrityError, match='ordinary regular file'):
        e.recover_staged_publication(server.configuration, row, read_only=True)
    target = tmp_path / 'real-memo.json'
    target.write_bytes(memo_bytes)
    memo_path.unlink()
    memo_path.symlink_to(target)
    with pytest.raises(e.IntegrityError, match='ordinary regular file'):
        e.recover_staged_publication(server.configuration, row, read_only=True)
    memo_path.unlink()

    # Same-content replacement with a different inode is not adopted when unsealed,
    # and raises IntegrityError once sealed as completed.
    memo_path.write_bytes(memo_bytes)
    memo_path.chmod(0o400)
    assert memo_path.stat().st_ino != row['staged_file_identity'][1]
    assert e.recover_staged_publication(server.configuration, row, read_only=True) is None
    completed_row = dict(row, state='completed')
    with pytest.raises(e.IntegrityError, match='changed'):
        e.recover_staged_publication(server.configuration, completed_row, read_only=True)

    # Malformed staged_file_identity fails closed before reading target.
    malformed = dict(row, staged_file_identity=[1, 2, 3])
    with pytest.raises(e.IntegrityError, match='malformed'):
        e.recover_staged_publication(server.configuration, malformed, read_only=True)

    # Symlink at submission-ledger.sqlite fails closed with IntegrityError.
    backup = tmp_path / 'ledger-backup.sqlite'
    server.ledger_path.rename(backup)
    server.ledger_path.symlink_to(backup)
    with pytest.raises(e.IntegrityError, match='symbolic link'):
        server.ledger.get(1, 'S001', read_only=True)


def test_handle_retry_seals_unsealed_memo_and_fetch_and_recovers_sealed_unknown_fetch(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    class Crash(BaseException):
        pass

    # 1. Unsealed memo retry seals the ledger row cleanly without re-dispatch.
    server = _server(tmp_path / 'memo', monkeypatch)
    args = ['memo', '--kind', 'next', '--text', 'Seal on retry']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
    saved = e.SubmissionLedgerContext.record_receipt
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *a, **kw: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, raw)
    monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    unsealed = server.ledger.get(1, 'S001', read_only=True)
    assert unsealed['state'] == 'dispatched' and unsealed['response'] is None

    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Unsealed memo retry must recover without redispatch'))
    bridge._handle(server, raw)
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0 and reply['result']['status'] == 'memo_recorded'
    assert reply['result']['memo_id'] == 'M001'
    sealed = server.ledger.get(1, 'S001', read_only=True)
    assert sealed['state'] == 'completed' and sealed['response_code'] == 0
    assert sealed['result_ref']['kind'] == 'memo'
    assert 'recovery' not in sealed['response'] and 'submission_ref' not in sealed['response']
    # Subsequent retry reads the sealed row cleanly.
    bridge._handle(server, raw)
    again = c.read(server.directory / 'response.json')
    assert again['code'] == 0 and again['result'] == reply['result']

    # 2. Unsealed fetch retry and unknown-state fetch retry both recover without re-transfer.
    for sealed_unknown in (False, True):
        case_root = tmp_path / ('fetch-sealed-unknown' if sealed_unknown else 'fetch-unsealed')
        server = _server(case_root, monkeypatch)
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        transfers = []
        adapter = _make_fetch_adapter(b'original', transfers=transfers)

        def fetch_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            try:
                result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
            except OSError:
                print(json.dumps(dict(status='unknown')))
                return 3
            print(json.dumps(result))
            return 0

        monkeypatch.setattr(e, 'main', fetch_main)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if Path(path).parent.name == 'fetches':
                if sealed_unknown:
                    raise OSError('simulated receipt write failure')
                raise Crash()
            return publish(path, *a, **kw)

        fetch_raw = bridge._encoded(dict(submission_ref='S001',
            arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
        monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
        if sealed_unknown:
            bridge._handle(server, fetch_raw)
            assert c.read(server.directory / 'response.json')['result']['status'] == 'unknown'
            assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'unknown'
        else:
            with pytest.raises(Crash):
                bridge._handle(server, fetch_raw)
            assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'dispatched'
            assert server.ledger.get(1, 'S001', read_only=True)['response'] is None

        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
        monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Fetch retry must recover without redispatch'))
        bridge._handle(server, fetch_raw)
        reply = c.read(server.directory / 'response.json')
        assert reply['code'] == 0 and reply['result']['status'] == 'fetched'
        assert reply['result']['path'] == 'code/model.py'
        assert transfers == ['/app/model.py']
        assert (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
        sealed_fetch = server.ledger.get(1, 'S001', read_only=True)
        assert sealed_fetch['state'] == 'completed' and sealed_fetch['result_ref']['kind'] == 'fetch'
        assert 'recovery' not in sealed_fetch['response'] and 'submission_ref' not in sealed_fetch['response']


@pytest.mark.parametrize('command', ['memo', 'fetch'])
def test_terminal_caller_error_handles_unsealed_fetch_and_late_recovery_by_submission_seq(
        tmp_path, monkeypatch, execution_registry, command):
    from scidiscovery.research_loop import atomic_files
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))

    class Crash(BaseException):
        pass

    if command == 'memo':
        s1_args = ['memo', '--kind', 'next', '--text', 'Earlier committed memo']
        saved = e.SubmissionLedgerContext.record_receipt
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', lambda *a, **kw: (_ for _ in ()).throw(Crash()))
        s1_raw = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
        with pytest.raises(Crash):
            bridge._handle(server, s1_raw)
        monkeypatch.setattr(e.SubmissionLedgerContext, 'record_receipt', saved)
    else:
        adapter = _make_fetch_adapter(b'original')

        def fetch_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            print(json.dumps(e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)))
            return 0

        monkeypatch.setattr(e, 'main', fetch_main)
        publish = atomic_files.publish_bytes

        def crash_receipt(path, *a, **kw):
            if Path(path).parent.name == 'fetches':
                raise Crash()
            return publish(path, *a, **kw)

        monkeypatch.setattr(atomic_files, 'publish_bytes', crash_receipt)
        s1_args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
        s1_raw = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
        with pytest.raises(Crash):
            bridge._handle(server, s1_raw)
        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)

    s1_unsealed = server.ledger.get(1, 'S001', read_only=True)
    assert s1_unsealed['state'] == 'dispatched' and s1_unsealed['submission_seq'] == 1

    # S002 (submission_seq=2): later command fails with CallerError.
    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'
    assert server.ledger.get(1, 'S002', read_only=True)['submission_seq'] == 2

    # Before lazy recovery, terminal_caller_error observes unsealed S001 strictly read-only.
    def forbidden(*a, **kw):
        raise AssertionError('terminal_caller_error must remain strictly read-only')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        result = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert result == dict(diagnostic='Correct the selected implementation', arguments=['compile'])
    assert server.ledger.get(1, 'S001', read_only=True) == s1_unsealed
    if command == 'fetch':
        assert not (Path(server.configuration['record_dir']) / 'fetches').exists()

    # Late recovery of older S001 (updating S001 after S002) still lets terminal_caller_error pick S002 by submission_seq.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Lazy recovery must not redispatch'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['resume', '--submission-ref', 'S001'])))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['code'] == 0
    s1_sealed = server.ledger.get(1, 'S001', read_only=True)
    s2_row = server.ledger.get(1, 'S002', read_only=True)
    assert s1_sealed['state'] == 'completed'
    assert s1_sealed['submission_seq'] == 1 < s2_row['submission_seq'] == 2
    assert s1_sealed['updated_at'] > s2_row['updated_at']
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Correct the selected implementation', arguments=['compile'],
    )


@pytest.mark.parametrize('payload', [
    {},
    dict(package={}, client={}, public={}),
    dict(package=dict(path='only-path'), client=dict(path='only-path'), public=dict(path='only-path')),
])
def test_compile_publication_with_malformed_proofs_raises_integrity_error(
        tmp_path, monkeypatch, execution_registry, payload):
    server = _server(tmp_path, monkeypatch)
    server.configuration['worker_view_version'] = 1
    receipt = tmp_path / 'publication.json'
    c.write(receipt, payload)
    request = dict(submission_ref='S001', arguments=['compile'])
    public_result = dict(status='compiled', path='artifacts/implementation.json')
    server.ledger.reserve(
        1, 'S001', attempt=0, command='compile',
        request_bytes=bridge._encoded(request),
        config_sha256=submission_ledger.canonical_sha256(server.configuration),
    )
    server.ledger.record_response(
        1, 'S001', state='completed', response_code=0,
        response_json=submission_ledger._dumps_json(public_result),
        result_ref=dict(kind='compile', path=str(receipt), proof=e.proof(receipt), response=public_result),
    )
    with pytest.raises(e.IntegrityError, match='immutable package'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


def test_memo_near_max_bytes_through_staged_publication_stays_compact_and_readable(tmp_path, execution_registry):
    _, config, _ = _w_config(tmp_path)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(tmp_path))
    cfg_sha = submission_ledger.canonical_sha256(config)
    sample = dict(version=1, sequence=1, memo_id='M001', scope=config['scope'], kind='next', text='x', refs=[])
    padding = e.MAX_BYTES - len(e.encoded(sample))
    assert padding > 0
    text = 'x' * (1 + padding)
    assert len(e.encoded(dict(sample, text=text))) == e.MAX_BYTES

    req1 = dict(submission_ref='S001', arguments=['memo', '--kind', 'next', '--text', 'compact'])
    ledger.reserve(1, 'S001', attempt=0, command='memo', request_bytes=bridge._encoded(req1), config_sha256=cfg_sha)
    ctx1 = e.SubmissionLedgerContext(ledger=ledger, step=1, submission_ref='S001', attempt=0)
    with e.submission_ledger_context(ctx1):
        result = e.publish_memo(config, kind='next', text=text)
    assert result['status'] == 'memo_recorded' and result['memo_id'] == 'M001'
    memo_path = Path(config['record_dir']) / 'memos/M001.json'
    assert memo_path.stat().st_size == e.MAX_BYTES
    assert memo_path.stat().st_mode & 0o777 == 0o400
    assert list(submission_ledger.staging_dir(ledger.path).iterdir()) == []
    loaded = e.load_memos(config['record_dir'], scope=config['scope'])
    assert len(loaded) == 1 and loaded[0]['text'] == text

    # Symlinked .submission-staging directory is rejected before staging.
    stage_dir = submission_ledger.staging_dir(ledger.path)
    stage_dir.rmdir()
    stage_dir.symlink_to(tmp_path / 'dangling-staging')
    req2 = dict(submission_ref='S002', arguments=['memo', '--kind', 'next', '--text', 'symlinked'])
    ledger.reserve(1, 'S002', attempt=0, command='memo', request_bytes=bridge._encoded(req2), config_sha256=cfg_sha)
    ctx2 = e.SubmissionLedgerContext(ledger=ledger, step=1, submission_ref='S002', attempt=0)
    with e.submission_ledger_context(ctx2), pytest.raises(e.IntegrityError, match='symbolic link'):
        e.publish_memo(config, kind='next', text='Symlinked staging rejected')


@pytest.mark.parametrize('collision', ['other_file', 'symlink', 'directory'])
def test_pre_link_crashed_fetch_collision_does_not_crash_terminal_caller_error(
        tmp_path, monkeypatch, execution_registry, collision):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
    work = server.work
    (work / 'code').mkdir(parents=True, exist_ok=True)
    (work / 'work').mkdir(parents=True, exist_ok=True)

    # Create an unsealed fetch row S001 staged in ledger before crashing prior to os.link.
    request = dict(submission_ref='S001', arguments=['fetch', '--source', '/app/a.py', '--to', 'code/a.py'])
    server.ledger.reserve(
        1, 'S001', attempt=0, command='fetch',
        request_bytes=bridge._encoded(request),
        config_sha256=submission_ledger.canonical_sha256(server.configuration),
    )
    staged_dir = work / 'work/.scid-fetch-prelink'
    staged_dir.mkdir(parents=True)
    staged = staged_dir / 'file'
    staged.write_bytes(b'from s001')
    destination = work / 'code/a.py'
    staged_proof = e.proof(staged)
    digest = hashlib.sha256(b'from s001').hexdigest()
    public_result = dict(status='fetched', source='/app/a.py', path='code/a.py', size_bytes=9, sha256=digest)
    server.ledger.record_staged_publication(
        1, 'S001',
        source_path='/app/a.py',
        destination_path=str(destination),
        staged_path=str(staged),
        staged_file_identity=list(staged_proof['file_stat']),
        expected_sha256=digest,
        result_ref=dict(
            kind='fetch', source='/app/a.py', path=str(destination), relative_path='code/a.py',
            size_bytes=9, sha256=digest, response=public_result,
        ),
    )
    if collision == 'other_file':
        destination.write_bytes(b'created by s002')
    elif collision == 'symlink':
        other = work / 'code/other.py'
        other.write_bytes(b'target')
        destination.symlink_to(other)
    else:
        destination.mkdir()
    row1 = server.ledger.get(1, 'S001', read_only=True)
    assert e.recover_container_fetch(server.configuration, row1, same_attempt=False, read_only=True) is None
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) is None


def test_real_cli_fetch_receipt_oserror_recovers_and_preserves_tamper_guards(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    def run_initial_failure(case_root, *, crash_before_seal=False):
        server = _server(case_root, monkeypatch)
        server.config_path.write_text(json.dumps(server.configuration))
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        transfers = []
        adapter = _make_fetch_adapter(b'original', transfers=transfers)
        monkeypatch.setattr(e, 'load', lambda config, **kw: adapter)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if Path(path).parent.name == 'fetches':
                raise OSError('simulated receipt write failure')
            return publish(path, *a, **kw)

        args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
        raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
        monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)

        class Crash(BaseException):
            pass

        if crash_before_seal:
            saved = server.ledger.record_response
            monkeypatch.setattr(server.ledger, 'record_response', lambda *a, **kw: (_ for _ in ()).throw(Crash()))
            with pytest.raises(Crash):
                bridge._handle(server, raw)
            monkeypatch.setattr(server.ledger, 'record_response', saved)
        else:
            bridge._handle(server, raw)
        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
        return server, raw, transfers

    # 1. Real-CLI integrity_error transitions cleanly to completed on same-ref retry and explicit resume.
    server, raw, transfers = run_initial_failure(tmp_path / 'sealed')
    first_reply = c.read(server.directory / 'response.json')
    assert first_reply['code'] == 3 and first_reply['result']['status'] == 'integrity_error'
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'integrity_error'
    assert not (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert (server.work / 'code/model.py').read_bytes() == b'original'

    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Fetch recovery must not re-load adapter'))
    bridge._handle(server, raw)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 0 and retry_reply['result']['status'] == 'fetched'
    assert retry_reply['result']['path'] == 'code/model.py'
    assert retry_reply['result']['sha256'] == hashlib.sha256(b'original').hexdigest()
    assert transfers == ['/app/model.py']
    assert (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    sealed = server.ledger.get(1, 'S001', read_only=True)
    assert sealed['state'] == 'completed' and sealed['result_ref']['kind'] == 'fetch'

    resume_raw = bridge._encoded(dict(submission_ref='S002', arguments=['resume', '--submission-ref', 'S001']))
    bridge._handle(server, resume_raw)
    resume_reply = c.read(server.directory / 'response.json')
    assert resume_reply['code'] == 0 and resume_reply['result']['status'] == 'fetched'
    assert resume_reply['result']['sha256'] == retry_reply['result']['sha256']
    assert transfers == ['/app/model.py']

    # 2. Both byte tamper and same-content different-inode replacement fail closed with integrity_error.
    for variant in ('tampered_bytes', 'same_content_new_inode'):
        server2, raw2, transfers2 = run_initial_failure(tmp_path / variant)
        assert c.read(server2.directory / 'response.json')['result']['status'] == 'integrity_error'
        dest = server2.work / 'code/model.py'
        if variant == 'tampered_bytes':
            dest.write_bytes(b'tampered')
        else:
            dest.unlink()
            dest.write_bytes(b'original')
        monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Tampered fetch must fail closed without re-load'))
        bridge._handle(server2, raw2)
        tampered_retry = c.read(server2.directory / 'response.json')
        assert tampered_retry['code'] == 3 and tampered_retry['result']['status'] == 'integrity_error'
        bridge._handle(server2, bridge._encoded(dict(submission_ref='S002',
            arguments=['resume', '--submission-ref', 'S001'])))
        tampered_resume = c.read(server2.directory / 'response.json')
        assert tampered_resume['code'] == 3 and tampered_resume['result']['status'] == 'integrity_error'
        assert not (Path(server2.configuration['record_dir']) / 'fetches/0001.json').exists()
        assert transfers2 == ['/app/model.py']

    # 3. Crash before sealing error response keeps row dispatched and recovers cleanly on retry and resume.
    server3, raw3, transfers3 = run_initial_failure(tmp_path / 'crash-window', crash_before_seal=True)
    row3 = server3.ledger.get(1, 'S001', read_only=True)
    assert row3['state'] == 'dispatched' and row3['response'] is None
    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Crash-window recovery must not re-load adapter'))
    bridge._handle(server3, raw3)
    crash_retry = c.read(server3.directory / 'response.json')
    assert crash_retry['code'] == 0 and crash_retry['result']['status'] == 'fetched'
    assert crash_retry['result']['path'] == 'code/model.py'
    assert (Path(server3.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert server3.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'
    assert transfers3 == ['/app/model.py']
    bridge._handle(server3, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    crash_resume = c.read(server3.directory / 'response.json')
    assert crash_resume['code'] == 0 and crash_resume['result']['status'] == 'fetched'


@pytest.mark.parametrize('initial_status', ['unknown', 'integrity_error'])
def test_sealed_recoverable_fetch_error_preserves_later_caller_error(
        tmp_path, monkeypatch, execution_registry, initial_status):
    from scidiscovery.research_loop import atomic_files
    server = _server(tmp_path, monkeypatch)
    server.config_path.write_text(json.dumps(server.configuration))
    _setup_terminal_caller_error_env(server, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))

    adapter = _make_fetch_adapter(b'original')
    publish = atomic_files.publish_bytes

    def fail_receipt(path, *a, **kw):
        if Path(path).parent.name == 'fetches':
            raise OSError('simulated receipt write failure')
        return publish(path, *a, **kw)

    s1_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
    if initial_status == 'integrity_error':
        monkeypatch.setattr(e, 'load', lambda config, **kw: adapter)
        bridge._handle(server, s1_raw)
    else:
        def unknown_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            try:
                result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
            except OSError:
                print(json.dumps(dict(status='unknown')))
                return 3
            print(json.dumps(result))
            return 0
        monkeypatch.setattr(e, 'main', unknown_main)
        bridge._handle(server, s1_raw)
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    s1_row = server.ledger.get(1, 'S001', read_only=True)
    assert s1_row['state'] == initial_status and s1_row['submission_seq'] == 1

    # S002 (submission_seq=2): later compile fails with CallerError.
    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'

    # Strictly read-only terminal_caller_error preserves S002 before S001 recovers.
    def forbidden(*a, **kw):
        raise AssertionError('terminal_caller_error must remain strictly read-only')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        before_recovery = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert before_recovery == dict(diagnostic='Correct the selected implementation', arguments=['compile'])
    assert not (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == initial_status

    # Recover S001 later, then confirm terminal_caller_error still preserves S002 by submission_seq.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Fetch recovery must not redispatch'))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'fetched'
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'
    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        after_recovery = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert after_recovery == dict(diagnostic='Correct the selected implementation', arguments=['compile'])

    # Deleting fetches/0001.json after recovery raises IntegrityError in terminal_caller_error.
    (Path(server.configuration['record_dir']) / 'fetches/0001.json').unlink()
    with pytest.raises(e.IntegrityError):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


def test_remount_st_dev_change_succeeds_and_inode_mismatch_fails_for_metadata_and_fetch(
        tmp_path, monkeypatch, execution_registry):
    # 1. Completed memo tolerates st_dev change on remount, rejects inode change.
    meta_server = _server(tmp_path / 'meta', monkeypatch)
    bridge._handle(meta_server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Acknowledged remount'])))
    assert c.read(meta_server.directory / 'response.json')['code'] == 0
    row = meta_server.ledger.get(1, 'S001', read_only=True)
    remounted_id = list(row['staged_file_identity'])
    remounted_id[0] += 77
    _sql_exec(
        meta_server.ledger_path,
        'UPDATE submissions SET staged_file_identity = ? WHERE step = 1 AND submission_ref = ?',
        (submission_ledger._dumps_json(remounted_id), 'S001'),
    )
    row = meta_server.ledger.get(1, 'S001', read_only=True)
    for read_only in (True, False):
        recovered = e.recover_staged_publication(meta_server.configuration, row, read_only=read_only)
        assert recovered is not None and recovered['memo_id'] == 'M001'
    wrong_inode = list(remounted_id)
    wrong_inode[1] += 1
    _sql_exec(
        meta_server.ledger_path,
        'UPDATE submissions SET staged_file_identity = ? WHERE step = 1 AND submission_ref = ?',
        (submission_ledger._dumps_json(wrong_inode), 'S001'),
    )
    row_bad = meta_server.ledger.get(1, 'S001', read_only=True)
    with pytest.raises(e.IntegrityError, match='changed'):
        e.recover_staged_publication(meta_server.configuration, row_bad, read_only=True)

    # 2. Receipted fetches/0001.json and pre-receipt destination tolerate st_dev change; inode mismatch fails closed.
    fetch_server = _server(tmp_path / 'fetch', monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=fetch_server.work))
    req = dict(submission_ref='S001', arguments=['fetch', '--source', '/app/remount.py', '--to', 'code/remount.py'])
    fetch_server.ledger.reserve(
        1, 'S001', attempt=0, command='fetch',
        request_bytes=bridge._encoded(req),
        config_sha256=submission_ledger.canonical_sha256(fetch_server.configuration),
    )
    ctx = e.SubmissionLedgerContext(ledger=fetch_server.ledger, step=1, submission_ref='S001', attempt=0)
    with e.submission_ledger_context(ctx):
        fetched = e.fetch_container_file(
            fetch_server.configuration, _make_fetch_adapter(b'remounted'),
            '/app/remount.py', fetch_server.work / 'code/remount.py',
        )
    assert fetched['status'] == 'fetched'
    records = e.Records(fetch_server.configuration)
    receipt_path = records.root / 'fetches/0001.json'
    receipt = c.read(receipt_path)
    receipt['file_stat'][0] += 77
    receipt_path.chmod(0o600)
    receipt_path.write_bytes(e.encoded(receipt))
    receipt_path.chmod(0o400)
    frow = fetch_server.ledger.get(1, 'S001', read_only=True)
    for read_only in (True, False):
        recovered = e.recover_container_fetch(fetch_server.configuration, frow, same_attempt=False, read_only=read_only)
        assert recovered is not None and recovered[0]['status'] == 'fetched' and recovered[1] == receipt_path
    receipt['file_stat'][1] += 1
    receipt_path.chmod(0o600)
    receipt_path.write_bytes(e.encoded(receipt))
    receipt_path.chmod(0o400)
    for read_only in (True, False):
        with pytest.raises(e.IntegrityError, match='prepared original'):
            e.recover_container_fetch(fetch_server.configuration, frow, same_attempt=False, read_only=read_only)

    # Pre-receipt remount (st_dev change in ledger staged_file_identity before fetches/0001.json exists).
    receipt_path.unlink()
    remounted_fetch_id = list(frow['staged_file_identity'])
    remounted_fetch_id[0] += 77
    _sql_exec(
        fetch_server.ledger_path,
        'UPDATE submissions SET staged_file_identity = ? WHERE step = 1 AND submission_ref = ?',
        (submission_ledger._dumps_json(remounted_fetch_id), 'S001'),
    )
    frow = fetch_server.ledger.get(1, 'S001', read_only=True)
    ro = e.recover_container_fetch(fetch_server.configuration, frow, same_attempt=False, read_only=True)
    assert ro is not None and ro[0]['status'] == 'fetched' and ro[1] is None
    rw = e.recover_container_fetch(fetch_server.configuration, frow, same_attempt=False, read_only=False)
    assert rw is not None and rw[0]['status'] == 'fetched' and rw[1] == receipt_path


def test_read_only_fetch_oserror_returns_none_and_corrupt_receipt_raises_integrity_error(
        tmp_path, monkeypatch, execution_registry):
    def setup_unsealed_fetch(case_root, relative_to, *, link_destination=False):
        server = _server(case_root, monkeypatch)
        _setup_terminal_caller_error_env(server, monkeypatch)
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        work = server.work
        (work / 'code').mkdir(parents=True, exist_ok=True)
        (work / 'work').mkdir(parents=True, exist_ok=True)
        request = dict(submission_ref='S001', arguments=['fetch', '--source', '/app/a.py', '--to', relative_to])
        server.ledger.reserve(
            1, 'S001', attempt=0, command='fetch',
            request_bytes=bridge._encoded(request),
            config_sha256=submission_ledger.canonical_sha256(server.configuration),
        )
        staged_dir = work / 'work/.scid-fetch-case'
        staged_dir.mkdir(parents=True)
        staged = staged_dir / 'file'
        staged.write_bytes(b'from s001')
        destination = work / relative_to
        if link_destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(staged, destination, follow_symlinks=False)
        staged_proof = e.proof(staged)
        digest = hashlib.sha256(b'from s001').hexdigest()
        public_result = dict(status='fetched', source='/app/a.py', path=relative_to, size_bytes=9, sha256=digest)
        row = server.ledger.record_staged_publication(
            1, 'S001',
            source_path='/app/a.py',
            destination_path=str(destination),
            staged_path=str(staged),
            staged_file_identity=list(staged_proof['file_stat']),
            expected_sha256=digest,
            result_ref=dict(
                kind='fetch', source='/app/a.py', path=str(destination), relative_path=relative_to,
                size_bytes=9, sha256=digest, response=public_result,
            ),
        )
        return server, row, destination

    # 1. NotADirectoryError: parent directory replaced by an ordinary file returns None cleanly.
    case1 = tmp_path / 'notdir'
    server1, row1, _ = setup_unsealed_fetch(case1, 'code/sub/a.py')
    (server1.work / 'code/sub').write_text('ordinary file instead of directory', encoding='utf-8')
    assert e.recover_container_fetch(server1.configuration, row1, same_attempt=False, read_only=True) is None
    assert bridge.terminal_caller_error(case1, dict(step=1), server1.record) is None

    # 2. PermissionError: chmod 000 on linked destination file returns None cleanly.
    case2 = tmp_path / 'perm'
    server2, row2, destination2 = setup_unsealed_fetch(case2, 'code/a.py', link_destination=True)
    destination2.chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert e.recover_container_fetch(server2.configuration, row2, same_attempt=False, read_only=True) is None
            assert bridge.terminal_caller_error(case2, dict(step=1), server2.record) is None
    finally:
        destination2.chmod(0o600)

    # 3. Corrupt fetches/0001.json (invalid JSON and malformed v3 schema) fails closed with IntegrityError.
    case3 = tmp_path / 'corrupt'
    server3, row3, destination3 = setup_unsealed_fetch(case3, 'code/a.py', link_destination=True)
    fetches = Path(server3.configuration['record_dir']) / 'fetches'
    fetches.mkdir(parents=True)
    receipt = fetches / '0001.json'
    receipt.write_bytes(b'{not valid json')
    with pytest.raises(e.IntegrityError, match='unreadable'):
        e.recover_container_fetch(server3.configuration, row3, same_attempt=False, read_only=True)
    with pytest.raises(e.IntegrityError, match='unreadable'):
        bridge.terminal_caller_error(case3, dict(step=1), server3.record)

    c.write(receipt, dict(
        version=3, sequence=1, scope=server3.configuration['scope'],
        submission=dict(step=1, submission_ref='S001'),
        source='/app/a.py', path=str(destination3), relative_path='code/a.py',
        size_bytes=9, sha256=hashlib.sha256(b'from s001').hexdigest(), file_stat=None,
    ))
    with pytest.raises(e.IntegrityError):
        e.recover_container_fetch(server3.configuration, row3, same_attempt=False, read_only=True)
    with pytest.raises(e.IntegrityError):
        bridge.terminal_caller_error(case3, dict(step=1), server3.record)


def test_scientific_caller_error_ignores_nested_probe_resumes_across_attempts(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    requests = [
        ('S001', ['run', '--probe', '--script', 'code/check.py']),
        ('S002', ['resume', '--submission-ref', 'S001']),
        ('S003', ['resume', '--submission-ref', 'S002']),
    ]
    for attempt, (reference, arguments) in enumerate(requests):
        _switch_attempt(server, attempt)
        bridge._configuration(server)  # Freeze every original used by the resume chain.
        server.ledger.reserve(1, reference, attempt=attempt, command=arguments[0],
            request_bytes=bridge._encoded(dict(submission_ref=reference, arguments=arguments)),
            config_sha256=server.config_sha256)

    _setup_terminal_caller_error_env(server, monkeypatch)

    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Fix the scientific inputs'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S004', arguments=['compile'])))
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix the scientific inputs', arguments=['compile'],
    )


@pytest.mark.parametrize('arguments,diagnostic', [
    (['run', '--script', 'code/main.py', '--question=--probe'], False),
    (['run', '--script', 'code/main.py', '--question', '--probe'], False),
    (['run', '--script', 'code/main.py', '--question', '--', '--probe'], False),
    (['run', '--script', 'code/main.py', '--', '--probe'], False),
    (['query', '--call-id', 'probe-first', '--call-id=science-last'], False),
    (['query', '--call-id=science-first', '--call-id', 'probe-last'], True),
    (['run', '--probe', '--script', 'code/check.py', '--question=--call-id'], True),
])
def test_terminal_probe_selection_consumes_option_values(
        tmp_path, monkeypatch, execution_registry, arguments, diagnostic):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    server.ledger.reserve(1, 'S001', attempt=0, command=arguments[0],
        request_bytes=bridge._encoded(dict(submission_ref='S001', arguments=arguments)),
        config_sha256=bridge._server_config_sha256(server))
    if arguments[0] == 'query':
        server.ledger.record_response(1, 'S001', state='integrity_error', response_code=3,
            response_json=submission_ledger._dumps_json(dict(status='integrity_error')),
            call_id=None, result_ref=None)
    monkeypatch.setattr(e, 'main', lambda argv: (
        print(json.dumps(e.caller_feedback(e.CallerError('Fix the scientific inputs')))), 2)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    result = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert result == (dict(diagnostic='Fix the scientific inputs', arguments=['compile']) if diagnostic else None)


@pytest.mark.parametrize('damage', ['config', 'request_ref', 'request_command'])
def test_diagnostic_ledger_rows_keep_frozen_request_and_config_checks(
        tmp_path, monkeypatch, execution_registry, damage):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    request = dict(submission_ref='S001', arguments=['run', '--probe', '--script', 'code/check.py'])
    server.ledger.reserve(1, 'S001', attempt=0, command='run', request_bytes=bridge._encoded(request),
        config_sha256=bridge._server_config_sha256(server))
    if damage == 'config':
        _sql_exec(server.ledger_path, 'UPDATE submissions SET config_sha256 = ? WHERE submission_ref = ?',
            ('0' * 64, 'S001'))
    else:
        if damage == 'request_ref':
            request['submission_ref'] = 'S099'
        else:
            request['arguments'] = ['query', '--call-id', 'P001']
        raw = bridge._encoded(request)
        _sql_exec(server.ledger_path,
            'UPDATE submissions SET request_json = ?, request_sha256 = ? WHERE submission_ref = ?',
            (raw.decode(), submission_ledger.raw_sha256(raw), 'S001'))
    with pytest.raises(e.IntegrityError, match='binding'):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


@pytest.mark.parametrize('reroute', ['target', 'attempt', 'response_hint'])
def test_resume_probe_selection_follows_immediate_request_and_verified_target(
        tmp_path, monkeypatch, execution_registry, reroute):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)
    for reference, arguments in [
            ('S001', ['run', '--script', 'code/science.py']),
            ('S002', ['run', '--probe', '--script', 'code/check.py']),
            ('S003', ['resume', '--submission-ref', 'S002' if reroute != 'response_hint' else 'S001'])]:
        server.ledger.reserve(1, reference, attempt=0, command=arguments[0],
            request_bytes=bridge._encoded(dict(submission_ref=reference, arguments=arguments)),
            config_sha256=bridge._server_config_sha256(server))
    reference = dict(kind='resume', target_ref='S001' if reroute in {'target', 'response_hint'} else 'S002',
        origin_attempt=1 if reroute == 'attempt' else 0)
    server.ledger.record_response(1, 'S003', state='completed', response_code=3,
        response_json=submission_ledger._dumps_json(dict(status='integrity_error', call_id='probe-hint')),
        result_ref=reference)
    monkeypatch.setattr(e, 'main', lambda argv: (
        print(json.dumps(e.caller_feedback(e.CallerError('Later scientific correction')))), 2)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S004', arguments=['compile'])))
    # Inspect only the resume and its acquired target rows, so the unresolved
    # scientific row cannot short-circuit the resume validation beforehand.
    original_list = server.ledger.list_for_attempt
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'list_for_attempt',
        lambda *args, **kwargs: [row for row in original_list(*args[1:], **kwargs)
            if row['submission_ref'] in {'S003', 'S004'}])
    if reroute == 'response_hint':
        assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) is None
    else:
        with pytest.raises(e.IntegrityError, match='originating'):
            bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


@pytest.mark.parametrize('arguments,expected', [
    (['query', '--call-id', 'probe-old', '--call-id=science-new'], ['science-new']),
    (['query', '--call-id=science-old', '--call-id', 'probe-new'], ['probe-new']),
    (['run', '--script', 'code/main.py', '--question=--call-id', '--', 'probe-new'], []),
])
def test_response_call_addressing_uses_actual_last_option(
        tmp_path, monkeypatch, arguments, expected):
    response_calls = bridge._response_calls
    server = _server(tmp_path, monkeypatch)
    inventory = {'probe-old', 'science-new', 'science-old', 'probe-new'}
    monkeypatch.setattr(e.Records, 'calls', lambda _: [Path(name) for name in sorted(inventory)])
    monkeypatch.setattr(bridge, '_call_evidence', lambda config, call_id: dict(call_id=call_id))
    calls = response_calls(server, dict(submission_ref='S001', arguments=arguments),
        dict(code=2, result=dict(status='unknown')), inventory, bound_rows={})
    assert [call['call_id'] for call in calls] == expected


@pytest.mark.parametrize('replacement', ['file', 'symlink', 'symlink_loop'])
def test_unbound_probe_topology_failure_seals_without_reading_target(
        tmp_path, monkeypatch, replacement):
    response_calls = bridge._response_calls
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', response_calls)
    directory = Path(server.configuration['record_dir']) / 'calls/probe-original'
    directory.parent.mkdir(parents=True, exist_ok=True)
    if replacement == 'file':
        directory.write_text('discarded diagnostic directory')
    elif replacement == 'symlink_loop':
        directory.symlink_to(directory)
    else:
        target = tmp_path / 'probe-target'
        target.mkdir()
        directory.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(bridge, '_execute', lambda *args, **kwargs: dict(code=3,
        result=dict(status='integrity_error', call_id='probe-original')))
    monkeypatch.setattr(bridge, '_call_evidence', lambda *args: pytest.fail('Do not read replaced probe target'))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['query', '--call-id', 'probe-original'])))
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 3 and reply['result']['status'] == 'integrity_error'
    row = server.ledger.get(1, 'S001', read_only=True)
    assert row['state'] == 'integrity_error' and row['response_code'] == 3
    assert row['response']['status'] == 'integrity_error'
    assert row['call_id'] == 'probe-original' and row['result_ref'] is None


def test_terminal_caller_error_uses_monotonic_submission_seq_despite_future_timestamps(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)

    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Earlier memo'])))
    assert c.read(server.directory / 'response.json')['code'] == 0
    assert server.ledger.get(1, 'S001', read_only=True)['submission_seq'] == 1

    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Fix compilation inputs'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'
    assert server.ledger.get(1, 'S002', read_only=True)['submission_seq'] == 2

    # Push S001 ledger timestamps far into the future; ordering stays strictly by submission_seq.
    future = time.time() + 10_000.0
    _sql_exec(
        server.ledger_path,
        'UPDATE submissions SET created_at = ?, updated_at = ? WHERE step = 1 AND submission_ref = ?',
        (future, future, 'S001'),
    )
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix compilation inputs', arguments=['compile'],
    )

    # Restarting with a fresh SubmissionLedger accessor continues monotonically from SQLite AUTOINCREMENT.
    server.ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    monkeypatch.setattr(e, 'main', lambda argv: (print(json.dumps(dict(status='described'))), 0)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003', arguments=['describe'])))
    assert server.ledger.get(1, 'S003', read_only=True)['submission_seq'] == 3
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix compilation inputs', arguments=['compile'],
    )


def test_invalid_submission_seq_and_config_sha256_raise_integrity_error(
        tmp_path, monkeypatch, execution_registry):
    server = _server(tmp_path, monkeypatch)
    _setup_terminal_caller_error_env(server, monkeypatch)

    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'First claim'])))
    monkeypatch.setattr(e, 'main',
        lambda argv: (print(json.dumps(e.caller_feedback(e.CallerError('Fix implementation')))), 2)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert server.ledger.get(1, 'S001', read_only=True)['submission_seq'] == 1
    assert server.ledger.get(1, 'S002', read_only=True)['submission_seq'] == 2

    # Tampered config_sha256 raises IntegrityError in terminal_caller_error.
    orig_sha = server.ledger.get(1, 'S002', read_only=True)['config_sha256']
    _sql_exec(
        server.ledger_path,
        'UPDATE submissions SET config_sha256 = ? WHERE step = 1 AND submission_ref = ?',
        ('0' * 64, 'S002'),
    )
    with pytest.raises(e.IntegrityError, match='binding changed'):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    _sql_exec(
        server.ledger_path,
        'UPDATE submissions SET config_sha256 = ? WHERE step = 1 AND submission_ref = ?',
        (orig_sha, 'S002'),
    )

    # Non-positive submission_seq in SQLite fails closed with IntegrityError.
    for invalid_seq in (0, -1):
        _sql_exec(
            server.ledger_path,
            'UPDATE submissions SET submission_seq = ? WHERE step = 1 AND submission_ref = ?',
            (invalid_seq, 'S002'),
        )
        with pytest.raises(e.IntegrityError, match='submission_seq is malformed'):
            bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


def test_real_local_register_recovery_survives_subsequent_collect_without_stubbing_response_calls(
        tmp_path, monkeypatch, execution_registry):
    real_response_calls = bridge._response_calls
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', real_response_calls)
    server.launch = lambda config, accepted, command, cwd: (command, cwd, None)
    original = {key: value for key, value in server.configuration.items() if key != 'execution_interface'}
    server.configuration.update(e.freeze(original, 'local_execution:command', path=server.config_path))
    server.config_path.write_text(json.dumps(server.configuration))
    script = server.work / 'code/train.py'
    script.write_text(
        "from pathlib import Path\nimport json\nd=Path('artifacts'); d.mkdir(exist_ok=True)\n"
        "(d/'result.json').write_text(json.dumps(dict(version=1, outputs=[], metrics=[dict(name='loss',value=0.25)])))\n"
        "(d/'model.bin').write_bytes(b'model')\n")

    # 1. Run a real completed Local call without writing execution-observation.json yet.
    with monkeypatch.context() as no_obs:
        no_obs.setattr(e, 'record_observation', lambda *a, **kw: None)
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=[
            'run', '--experiment-dir', 'code', '--script', 'code/train.py',
            '--declare', 'base', '--question', 'Check measured model',
            '--retain', 'artifacts/model.bin'])))
    run_reply = c.read(server.directory / 'response.json')
    assert run_reply['code'] == 0, run_reply
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    call_dir = Path(server.configuration['record_dir']) / 'calls' / call_id
    assert (call_dir / 'completed.json').exists()
    assert not (call_dir / 'execution-observation.json').exists()

    # 2. First register commits registrations/0001.json then fails before ledger seal -> integrity_error.
    reg_args = ['register', '--call-id', call_id, '--artifact', 'artifacts/model.bin']
    reg_raw = bridge._encoded(dict(submission_ref='S002', arguments=reg_args))
    orig_record_response = server.ledger.record_response

    def fail_seal(*args, **kwargs):
        raise OSError('simulated ledger seal failure')

    monkeypatch.setattr(server.ledger, 'record_response', fail_seal)
    bridge._handle(server, reg_raw)
    monkeypatch.setattr(server.ledger, 'record_response', orig_record_response)
    first_reg = c.read(server.directory / 'response.json')
    assert first_reg['code'] == 3 and first_reg['result']['status'] == 'integrity_error'
    reg_path = call_dir / 'registrations/0001.json'
    assert reg_path.exists()
    s2_unsealed = server.ledger.get(1, 'S002', read_only=True)
    assert s2_unsealed['state'] == 'dispatched' and s2_unsealed['call_id'] == call_id

    # 3. Retry same-ref recovers 'registered' and seals S002 in the ledger.
    monkeypatch.setattr(e, 'publish_registration',
        lambda *a, **kw: pytest.fail('register retry must recover without re-execution'))
    bridge._handle(server, reg_raw)
    recovered_reply = c.read(server.directory / 'response.json')
    assert recovered_reply['code'] == 0 and recovered_reply['result']['status'] == 'registered'
    assert recovered_reply['result']['call_id'] == call_id
    s2_sealed = server.ledger.get(1, 'S002', read_only=True)
    assert s2_sealed['state'] == 'completed' and s2_sealed['call_id'] == call_id
    assert s2_sealed['result_ref']['kind'] == 'register'

    # 4. Real exp collect writes execution-observation.json.
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['collect', '--call-id', call_id])))
    collect_reply = c.read(server.directory / 'response.json')
    assert collect_reply['code'] == 0, collect_reply
    assert collect_reply['result']['status'] == 'collected'
    assert (call_dir / 'execution-observation.json').exists()

    # 5. Subsequent same-ref retry AND exp resume BOTH return exact same 'registered' result with 1 candidate.
    bridge._handle(server, reg_raw)
    retry_after_collect = c.read(server.directory / 'response.json')
    assert retry_after_collect['code'] == 0 and retry_after_collect['result'] == recovered_reply['result']
    assert len(e.call_registrations(call_dir, call_id=call_id, scope=server.configuration['scope'])) == 1

    bridge._handle(server, bridge._encoded(dict(submission_ref='S004',
        arguments=['resume', '--submission-ref', 'S002'])))
    resume_after_collect = c.read(server.directory / 'response.json')
    assert resume_after_collect['code'] == 0 and resume_after_collect['result']['status'] == 'registered'
    assert resume_after_collect['result']['candidate_id'] == recovered_reply['result']['candidate_id']
    assert bridge._recover_submission(server, ['resume', '--submission-ref', 'S002'])['result']['status'] == 'registered'

    # 6. Tampering registrations/0001.json still fails closed with IntegrityError.
    tampered = c.read(reg_path)
    tampered['declaration']['label'] = 'tampered'
    reg_path.unlink()
    c.write(reg_path, tampered)
    reg_path.chmod(0o400)
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S002'])
    bridge._handle(server, reg_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'


def test_cross_attempt_handle_retained_recovers_and_preserves_origin_attempt(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    class Crash(BaseException):
        pass

    # 1. Unsealed memo on Attempt 0 recovered via Attempt 1 retained handle keeps original_attempt=0.
    with monkeypatch.context() as mp:
        server = _server(tmp_path / 'memo', mp)
        raw = bridge._encoded(dict(submission_ref='S001',
            arguments=['memo', '--kind', 'next', '--text', 'Cross-attempt immutability']))
        saved = server.ledger.record_response
        mp.setattr(server.ledger, 'record_response', lambda *a, **kw: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        mp.setattr(server.ledger, 'record_response', saved)
        row_before = server.ledger.get(1, 'S001', read_only=True)
        assert row_before['state'] == 'dispatched' and row_before['original_attempt'] == 0
        attempt0_sha = row_before['config_sha256']

        _switch_attempt(server, 1)
        mp.setattr(e, 'main', lambda *a: pytest.fail('Cross-attempt retained retry must not redispatch'))
        bridge._handle(server, raw, retained=True)
        reply = c.read(server.directory / 'response.json')
        assert reply['code'] == 0 and reply['result']['status'] == 'memo_recorded'
        assert reply['result']['memo_id'] == 'M001'
        row_after = server.ledger.get(1, 'S001', read_only=True)
        assert row_after['state'] == 'completed'
        assert row_after['original_attempt'] == 0
        assert row_after['submission_seq'] == 1
        assert row_after['config_sha256'] == attempt0_sha
        resumed = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
        assert resumed['result']['recovery']['attempt'] == 0
        assert resumed['result']['recovery']['current_attempt_match'] is False

    # 2. Failed-receipt fetch on Attempt 0 recovered via Attempt 1 retained handle keeps original_attempt=0.
    with monkeypatch.context() as mp:
        server2 = _server(tmp_path / 'fetch', mp)
        server2.config_path.write_text(json.dumps(server2.configuration))
        mp.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server2.work))
        transfers = []
        adapter = _make_fetch_adapter(b'original', transfers=transfers)
        mp.setattr(e, 'load', lambda config, **kw: adapter)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if Path(path).parent.name == 'fetches':
                raise OSError('simulated receipt write failure')
            return publish(path, *a, **kw)

        raw2 = bridge._encoded(dict(submission_ref='S001',
            arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
        mp.setattr(atomic_files, 'publish_bytes', fail_receipt)
        bridge._handle(server2, raw2)
        mp.setattr(atomic_files, 'publish_bytes', publish)
        row2_before = server2.ledger.get(1, 'S001', read_only=True)
        assert row2_before['state'] == 'integrity_error' and row2_before['original_attempt'] == 0
        attempt0_sha2 = row2_before['config_sha256']

        _switch_attempt(server2, 1)
        mp.setattr(e, 'load', lambda *a, **kw: pytest.fail('Cross-attempt fetch must not re-load adapter'))
        bridge._handle(server2, raw2, retained=True)
        reply2 = c.read(server2.directory / 'response.json')
        assert reply2['code'] == 0 and reply2['result']['status'] == 'fetched'
        assert transfers == ['/app/model.py']
        row2_after = server2.ledger.get(1, 'S001', read_only=True)
        assert row2_after['state'] == 'completed'
        assert row2_after['original_attempt'] == 0
        assert row2_after['submission_seq'] == 1
        assert row2_after['config_sha256'] == attempt0_sha2
        resumed2 = bridge._recover_submission(server2, ['resume', '--submission-ref', 'S001'])
        assert resumed2['result']['recovery']['attempt'] == 0
        assert resumed2['result']['recovery']['current_attempt_match'] is False


def test_call_tracking_commands_recovery_and_tamper_detection(tmp_path, monkeypatch, execution_registry):
    real_response_calls = bridge._response_calls
    server = _server(tmp_path / 'local-calls', monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', real_response_calls)
    server.launch = lambda config, accepted, command, cwd: (command, cwd, None)
    original = {key: value for key, value in server.configuration.items() if key != 'execution_interface'}
    server.configuration.update(e.freeze(original, 'local_execution:command', path=server.config_path))
    server.config_path.write_text(json.dumps(server.configuration))
    script = server.work / 'code/train.py'
    script.write_text(
        "from pathlib import Path\nimport json\nd=Path('artifacts'); d.mkdir(exist_ok=True)\n"
        "(d/'result.json').write_text(json.dumps(dict(version=1, outputs=[], metrics=[dict(name='loss',value=0.25)])))\n"
        "(d/'model.bin').write_bytes(b'model')\n")

    # 1. Real run, query, collect, reconcile on a completed call with execution-observation.json.
    run_raw = bridge._encoded(dict(submission_ref='S001', arguments=[
        'run', '--experiment-dir', 'code', '--script', 'code/train.py',
        '--declare', 'base', '--question', 'Measure loss', '--retain', 'artifacts/model.bin']))
    bridge._handle(server, run_raw)
    run_reply = c.read(server.directory / 'response.json')
    assert run_reply['code'] == 0 and run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    call_dir = Path(server.configuration['record_dir']) / 'calls' / call_id
    assert (call_dir / 'execution-observation.json').exists()

    query_raw = bridge._encoded(dict(submission_ref='S002', arguments=['query', '--call-id', call_id]))
    collect_raw = bridge._encoded(dict(submission_ref='S003', arguments=['collect', '--call-id', call_id]))
    reconcile_raw = bridge._encoded(dict(submission_ref='S004', arguments=['reconcile', '--call-id', call_id]))
    for raw, expected_code in [(query_raw, 0), (collect_raw, 0), (reconcile_raw, 0)]:
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json')['code'] == expected_code

    for ref in ('S001', 'S002', 'S003', 'S004'):
        row = server.ledger.get(1, ref, read_only=True)
        assert row['state'] == 'completed' and row['call_id'] == call_id and row['result_ref']['kind'] == 'calls'

    # Retry and resume all 4 commands cleanly without re-executing e.main.
    real_main = e.main
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Completed call-tracking command must not re-execute'))
    for ref, raw in [('S001', run_raw), ('S002', query_raw), ('S003', collect_raw), ('S004', reconcile_raw)]:
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json')['code'] == 0
        resumed = bridge._recover_submission(server, ['resume', '--submission-ref', ref])
        assert resumed['code'] == 0 and resumed['result']['recovery']['current_attempt_match'] is True

    # Cross-attempt resume on a call-tracking command requires explicit reconciliation.
    _switch_attempt(server, 1)
    cross = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert cross['result']['status'] == 'unknown'
    assert cross['result']['handoff']['reason'] == 'original_attempt_reconciliation_required'
    assert cross['result']['recovery']['attempt'] == 0 and cross['result']['recovery']['current_attempt_match'] is False
    _switch_attempt(server, 0)

    # 2. Pending (dispatched) call without execution-observation.json returns unknown on retry without re-dispatch.
    monkeypatch.setattr(e, 'main', real_main)
    with monkeypatch.context() as no_obs:
        no_obs.setattr(e, 'record_observation', lambda *a, **kw: None)
        pending_raw = bridge._encoded(dict(submission_ref='S005', arguments=[
            'run', '--experiment-dir', 'code', '--script', 'code/train.py',
            '--declare', 'second', '--question', 'Measure second loss']))
        bridge._handle(server, pending_raw)
    pending_call = c.read(server.directory / 'response.json')['result']['call_id']
    assert server.ledger.get(1, 'S005', read_only=True)['state'] == 'dispatched'
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Dispatched call retry must not re-execute'))
    bridge._handle(server, pending_raw)
    pending_retry = c.read(server.directory / 'response.json')
    assert pending_retry['code'] == 2 and pending_retry['result']['status'] == 'unknown'
    assert pending_retry['result']['call_id'] == pending_call

    # 3. Deleting execution-observation.json or tampering accepted.json fails closed with IntegrityError.
    (call_dir / 'execution-observation.json').unlink()
    for ref, raw in [('S001', run_raw), ('S002', query_raw), ('S003', collect_raw), ('S004', reconcile_raw)]:
        with pytest.raises(e.IntegrityError):
            bridge._recover_submission(server, ['resume', '--submission-ref', ref])
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'
    pending_accepted = Path(server.configuration['record_dir']) / 'calls' / pending_call / 'accepted.json'
    pending_accepted.chmod(0o600)
    pending_accepted.write_text('{}', encoding='utf-8')
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S005'])
    bridge._handle(server, pending_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'

    # 4. retire command seals completed with submission-retirement.json and detects retirement tamper.
    retire_server = _server(tmp_path / 'retire-case', monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', real_response_calls)
    retire_dir = Path(retire_server.configuration['record_dir']) / 'calls/call-retire'
    retire_dir.mkdir(parents=True)
    retire_script = retire_dir / 'source.py'
    retire_script.write_text('print("retired")\n', encoding='utf-8')
    retire_accepted = dict(
        call_id='call-retire',
        scope=retire_server.configuration['scope'],
        script=e.proof(retire_script),
        interface={},
        snapshot_files=[],
    )
    c.write(retire_dir / 'accepted.json', retire_accepted)
    retirement_path = retire_dir / 'submission-retirement.json'
    c.write(retirement_path, dict(version=2, kind='permanent_not_submitted', call_id='call-retire'))

    class RetireRecords:
        def __init__(self, config):
            self.root = Path(config['record_dir'])
        def calls(self):
            return [retire_dir]
        def directory(self, call):
            assert call == 'call-retire'
            return retire_dir
        def accepted(self, call):
            assert call == 'call-retire'
            return retire_accepted
        def external(self, call):
            return None

    monkeypatch.setattr(e, 'Records', RetireRecords)
    monkeypatch.setattr(e, '_observation_file_roles', lambda *a, **kw: ([], []))
    monkeypatch.setattr(e, 'verify_retirement', lambda value, *a, **kw: (
        None if value.get('kind') == 'permanent_not_submitted' else (_ for _ in ()).throw(e.IntegrityError('bad'))
    ))
    monkeypatch.setattr(e, 'main', lambda argv: (
        print(json.dumps(dict(call_id='call-retire', status='not_submitted'))), 0
    )[1])
    retire_raw = bridge._encoded(dict(submission_ref='S001', arguments=['retire', '--call-id', 'call-retire']))
    bridge._handle(retire_server, retire_raw)
    assert c.read(retire_server.directory / 'response.json')['result']['status'] == 'not_submitted'
    retire_row = retire_server.ledger.get(1, 'S001', read_only=True)
    assert retire_row['state'] == 'completed' and retire_row['call_id'] == 'call-retire'
    assert retire_row['result_ref']['kind'] == 'calls'

    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Retire retry must not re-execute'))
    bridge._handle(retire_server, retire_raw)
    assert c.read(retire_server.directory / 'response.json')['result']['status'] == 'not_submitted'
    assert bridge._recover_submission(retire_server, ['resume', '--submission-ref', 'S001'])['result']['status'] == 'not_submitted'

    retirement_path.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(retire_server, ['resume', '--submission-ref', 'S001'])
    bridge._handle(retire_server, retire_raw)
    assert c.read(retire_server.directory / 'response.json')['result']['status'] == 'integrity_error'


def test_non_call_tracking_error_preserves_staged_ref_and_omits_calls_ref(tmp_path, monkeypatch):
    """P1 regression: register/note unknown/integrity_error never writes kind='calls' result_ref."""
    server = _server(tmp_path, monkeypatch)
    call_dir = _install_register_call(server, monkeypatch, call_id='call-reg')
    reg_path = call_dir / 'registrations/0001.json'
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_bytes = e.encoded(dict(call_id='call-reg', scope=server.configuration['scope'], artifact='artifacts/model.bin'))
    reg_path.write_bytes(reg_bytes)
    reg_stat = e.proof(reg_path)['file_stat']
    reg_sha = submission_ledger.raw_sha256(reg_bytes)
    reg_resp = dict(status='registered', call_id='call-reg', candidate_id='W001-C001/artifacts/model.bin',
        reference='W001-C001/artifacts/model.bin')

    def fail_after_stage(server_obj, arguments, *, submission_ref=None, ledger_context=None, note_ack=None):
        if arguments[0] == 'register':
            ledger_context.record_staged_publication(
                call_id='call-reg',
                destination_path=str(reg_path),
                staged_path=None,
                staged_file_identity=list(reg_stat),
                expected_sha256=reg_sha,
                result_ref=dict(kind='register', path=str(reg_path), call_id='call-reg', response=reg_resp),
            )
            return dict(code=3, result=dict(status='unknown', call_id='call-reg', note='post-link sync error'))
        return dict(code=3, result=dict(status='unknown', call_id='call-reg', note='note provider unknown'))

    monkeypatch.setattr(bridge, '_execute', fail_after_stage)
    reg_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['register', '--call-id', 'call-reg', '--artifact', 'artifacts/model.bin']))
    bridge._handle(server, reg_raw)
    row1 = server.ledger.get(1, 'S001', read_only=True)
    assert row1['state'] == 'unknown' and row1['result_ref']['kind'] == 'register'

    note_file = server.work / 'work/note.txt'
    note_file.parent.mkdir(parents=True, exist_ok=True)
    note_file.write_text('note body\n', encoding='utf-8')
    note_raw = bridge._encoded(dict(submission_ref='S002',
        arguments=['note', '--call-id', 'call-reg', '--note-id', 'n1', '--note-file', str(note_file)]))
    bridge._handle(server, note_raw)
    row2 = server.ledger.get(1, 'S002', read_only=True)
    assert row2['state'] == 'unknown' and row2['result_ref'] is None and row2['call_id'] is None

    # Register row remains cleanly recoverable on both same-ref retry and exp resume!
    monkeypatch.setattr(bridge, '_execute', lambda *a, **kw: pytest.fail('Must recover without re-executing'))
    resumed = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert resumed['code'] == 0 and resumed['result']['status'] == 'registered'
    assert server.ledger.get(1, 'S001', read_only=True)['state'] == 'completed'


def test_readonly_ledger_creates_no_wal_or_shm_and_reads_in_readonly_dir(tmp_path):
    """P2 regression: read_only=True on clean WAL DB leaves zero -wal/-shm and succeeds under 0500."""
    host_runtime = tmp_path / 'host-runtime'
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(tmp_path))
    raw = b'{"arguments":["capabilities"],"submission_ref":"S001"}\n'
    created, _ = ledger.reserve(
        1, 'S001', attempt=0, command='capabilities', request_bytes=raw,
        config_sha256=submission_ledger.canonical_sha256({'k': 1}),
    )
    assert created is True
    wal = Path(f'{ledger.path}-wal')
    shm = Path(f'{ledger.path}-shm')
    assert not wal.exists() and not shm.exists()

    # Writable directory: read_only=True must NOT create or leave behind -wal / -shm.
    row = ledger.get(1, 'S001', read_only=True)
    assert row is not None and row['submission_ref'] == 'S001'
    assert len(ledger.list_for_attempt(1, 0, read_only=True)) == 1
    assert not wal.exists() and not shm.exists()

    # Strictly read-only directory (0o500): read_only=True must still succeed cleanly.
    host_runtime.chmod(0o500)
    try:
        ro_row = ledger.get(1, 'S001', read_only=True)
        assert ro_row == row
        assert ledger.list_for_step(1, read_only=True) == [row]
        assert not wal.exists() and not shm.exists()
    finally:
        host_runtime.chmod(0o700)


def test_oversize_bridge_response_preserves_original_call(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', lambda *a, **kw: [])
    monkeypatch.setattr(bridge, '_execute', lambda *a, **kw: dict(code=0, result=dict(
        status='unknown', accepted=True, call_id='original', note='x' * bridge.MAX_BYTES)))
    bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=['run'])))
    result = json.loads((server.directory / 'response.json').read_text())['result']
    assert result.get('accepted') is True, str(result)[:400]
    assert result['call_id'] == result['handoff']['call_id'] == 'original'
    assert result['handoff']['action'] == 'reconcile_or_stop'
