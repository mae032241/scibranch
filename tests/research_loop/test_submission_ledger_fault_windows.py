"""Protocol 34 Batch 5: 9 Fault-Window Acceptance Suite for the SQLite submission ledger.

Covers all 9 required fault-window acceptance scenarios in the fast deterministic
source lane plus bridge.serve() and subprocess exp CLI round-trips using a
forked Linux bridge or a fresh macOS interpreter in the process_e2e lane.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from execution_fixtures import DifferentExternalIdentity, execution_registry, remote_registry
from test_mutable_run_inputs import fixed_code

from scidiscovery.research_loop import (
    accepted_budget,
    atomic_files,
    budget,
    contracts as c,
    controller,
    delivery,
    execution,
    experiment_client,
    experiments as e,
    fork_runtime,
    fork_service,
    fork_sources,
    generic_delivery,
    generic_results,
    history,
    instance_archive,
    local_experiments,
    native,
    originals,
    runtime,
    submission_ledger,
    worker_execution_bridge as bridge,
)


class _SimulatedCrash(BaseException):
    """Uncaught abrupt process crash (bypasses bridge ``except Exception``)."""


def _local_launch(config, accepted, command, cwd):
    """Bind the call's retained outputs directory to ``<cwd>/artifacts``."""
    target = local_experiments.artifact_directory(config, accepted['call_id'])
    target.mkdir(parents=True, exist_ok=True)
    link = Path(cwd) / 'artifacts'
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)
    return command, cwd, lambda *args: link.unlink(missing_ok=True)


def _prepare_instance(
    tmp_path,
    *,
    name='instance',
    experiment_mode='local',
    execution_config=None,
    delivery_policy=None,
    resume_policy=None,
    max_tokens=200_000,
    max_seconds=3600,
    max_steps=12,
):
    root = tmp_path / name
    public = tmp_path / f'{name}-public'
    public.mkdir(parents=True, exist_ok=True)
    objective = public / 'objective.md'
    objective.write_text('Protocol 34 Batch 5 fault-window acceptance fixture.\n', encoding='utf-8')
    if execution_config is None and experiment_mode == 'local':
        execution_config = dict(
            executor='local_execution:command',
            configuration=dict(run_argv=[sys.executable], max_seconds=60),
        )
    node_budget_policy = (
        {role: dict(max_observed_tokens=20_000, max_seconds=120) for role in 'HWAE'}
        if (resume_policy is not None or delivery_policy is not None)
        else None
    )
    controller.prepare(
        root,
        objective,
        public,
        [sys.executable],
        max_tokens=max_tokens,
        max_seconds=max_seconds,
        max_steps=max_steps,
        model='fixture-model',
        reasoning_effort='medium',
        search_policy=None,
        experiment_mode=experiment_mode,
        execution_config=execution_config,
        node_budget_policy=node_budget_policy,
        delivery_policy=delivery_policy,
        resume_policy=resume_policy,
    )
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'fault-window acceptance fixture')
    return root


def _bind_attempt(
    root,
    step,
    job,
    *,
    attempt=0,
    executor='local_execution:command',
    exec_config=None,
    prior_meter=None,
):
    work = c.workspace(root, step)
    origin = execution.origin(root, step)
    if exec_config is None:
        exec_config = (
            dict(run_argv=[sys.executable], max_seconds=60)
            if executor == 'local_execution:command'
            else dict(max_seconds=60)
        )
    if attempt == 0:
        origin.mkdir(parents=True, exist_ok=True)
        budget_slice = budget.accept_node(root, job)
        intent = dict(
            step=step,
            task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
            **(dict(budget_slice=budget_slice) if budget_slice is not None else {}),
            **native.profiles.binding(c.settings(root), job),
        )
        accepted_budget.accept_native(root, step, origin, intent)
    elif attempt == 1:
        meter = prior_meter or dict(input_tokens=120, cached_input_tokens=20, output_tokens=30)
        origin_intent = c.read(c.regular(origin / 'native-intent.json'))
        outcome_slice = (
            dict(budget.node_report(root, job, origin_intent, meter), usage_observed=True)
            if origin_intent.get('budget_slice') is not None
            else None
        )
        c.write(origin / 'usage.json', meter)
        c.write(
            origin / 'native-outcome.json',
            dict(
                returncode=1,
                stop_reason='interrupted',
                native_started=False,
                cleanup='observed_group_cleaned',
                usage=native.usage(root),
                **(dict(budget_slice=outcome_slice) if outcome_slice is not None else {}),
            ),
        )
        accepted_budget.accept_terminal(root, step, origin, meter=meter, unknown=False)
        cont_slice = (
            budget.accept_continuation(root, job, [origin])
            if origin_intent.get('budget_slice') is not None
            else None
        )
        record1 = origin / 'continuations' / '001'
        record1.mkdir(parents=True, exist_ok=True)
        intent1 = dict(
            step=step,
            attempt=1,
            task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
            root_intent_ref=c.record_ref(c.regular(origin / 'native-intent.json')),
            previous=execution.proof(origin),
            continuation_kind='repair',
            **(dict(budget_slice=cont_slice) if cont_slice is not None else {}),
            **native.profiles.binding(c.settings(root), job),
        )
        accepted_budget.accept_native(root, step, record1, intent1)
    else:
        raise ValueError(f'Unsupported test attempt {attempt}')
    config_path = work / 'work/experiment-config.json'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = e.configure(root, step, executor, exec_config, config_path)
    return work, config, config_path


def _make_bridge_server(root, step, attempt, config_path, config, *, launch=_local_launch):
    work = c.workspace(root, step)
    directory = work / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    client_stub = c.read(c.regular(config_path))
    resolved = experiment_client.resolve(config_path, client_stub)
    assert resolved == config
    private = Path(config['record_dir']).parent
    diagnostic = private / 'bridge-diagnostics'
    diagnostic.mkdir(mode=0o700, parents=True, exist_ok=True)
    ledger_file = submission_ledger.for_configuration(config, root=root)
    record = execution.record(root, step, attempt)
    identity = execution.identity(root, step, attempt)
    return SimpleNamespace(
        directory=directory,
        work=work,
        config_path=config_path,
        client=client_stub,
        configuration=config,
        root=root,
        ledger_path=ledger_file,
        config_sha256=submission_ledger.canonical_sha256(config),
        launch=launch,
        environment={},
        diagnostic_clean=lambda value, limit: value[:limit] if limit is not None else value,
        diagnostic=diagnostic / 'latest-error.json',
        record=record,
        identity=identity,
        stop=threading.Event(),
    )


def _send(server, submission_ref, arguments, *, retained=False):
    raw = bridge._encoded(dict(submission_ref=submission_ref, arguments=arguments))
    bridge._handle(server, raw, retained=retained)
    return raw, c.read(server.directory / 'response.json')


def _seal_w_step(root, step, payload, *, attempt=0):
    record = execution.record(root, step, attempt)
    job = c.read(c.regular(root / 'jobs' / f'{step:03d}.json'))
    cur_intent = c.read(c.regular(record / 'native-intent.json'))
    full = {
        'consultation_question': None,
        'implementation_selection': None,
        'mechanism_findings': None,
        'candidate_nominations': None,
        **payload,
    }
    meter = dict(input_tokens=10, cached_input_tokens=2, output_tokens=4)
    outcome_slice = (
        dict(budget.node_report(root, job, cur_intent, meter), usage_observed=True)
        if cur_intent.get('budget_slice') is not None
        else None
    )
    c.write(record / 'science-output.json', full)
    c.write(record / 'usage.json', meter)
    extra = {}
    if attempt >= 1:
        boot_id = budget.clock_stamp()['boot_id']
        binding = dict(path=str(record / 'native-intent.json'))
        processes = {}
        for index, name in enumerate(('runner-process.json', 'native-process.json'), 1):
            pid = 100000 + index
            c.write(
                record / name,
                dict(
                    task_ref=binding,
                    boot_id=boot_id,
                    pid=pid,
                    start_ticks=2000 + index,
                    pgid=pid,
                    sid=pid,
                    ppid=999,
                ),
            )
            processes[name] = dict(path=str(record / name))
        extra['execution_processes'] = processes
    c.write(
        record / 'native-outcome.json',
        dict(
            returncode=0,
            stop_reason=None,
            native_started=attempt >= 1,
            cleanup='observed_group_cleaned',
            usage=native.usage(root),
            raw_ref=c.file_ref(record / 'science-output.json'),
            **(dict(budget_slice=outcome_slice) if outcome_slice is not None else {}),
            **extra,
        ),
    )
    return c.seal_result(root, step)


def _run_exp_cli(submission_dir, arguments):
    cmd = [
        sys.executable,
        '-m',
        'scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory',
        str(submission_dir),
        '--',
        *arguments,
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=os.environ.copy(),
    )
    assert completed.stdout.strip(), f'Empty exp stdout (rc={completed.returncode}): {completed.stderr}'
    return completed.returncode, json.loads(completed.stdout)


# ---------------------------------------------------------------------------
# Fault Window 1: Register interrupted after commit -> recover -> collect -> retry
# ---------------------------------------------------------------------------


def test_fw1_register_interrupted_after_commit_recovers_survives_collect_and_retry(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    script = work / 'code/train.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"candidate-bytes-v1")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "loss", "value": 0.125, "direction": "min"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    # S001: Real Local exp run produces artifact and completed.json; defer
    # execution-observation.json so S003 exp collect writes it after register.
    real_record_observation = e.record_observation
    monkeypatch.setattr(e, 'record_observation', lambda *args, **kwargs: None)
    _, run_reply = _send(
        server,
        'S001',
        [
            'run',
            '--experiment-dir', 'experiments/baseline',
            '--script', 'code/train.py',
            '--declare', 'baseline',
            '--question', 'Measure baseline loss',
            '--criterion', 'Keep if loss < 0.5',
        ],
    )
    monkeypatch.setattr(e, 'record_observation', real_record_observation)
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    call_dir = e.Records(config).directory(call_id)
    assert (call_dir / 'completed.json').is_file()
    assert not (call_dir / 'execution-observation.json').exists()

    # S002: exp register commits registrations/0001.json via staged os.link,
    # then crashes before sealing completed in the SQLite ledger.
    register_args = [
        'register',
        '--call-id', call_id,
        '--artifact', 'artifacts/model.bin',
        '--label', 'Baseline candidate',
        '--metric', 'loss',
    ]
    register_calls = []
    real_publish_registration = e.publish_registration

    def counted_publish_registration(*args, **kwargs):
        register_calls.append(1)
        return real_publish_registration(*args, **kwargs)

    real_record_response = submission_ledger.SubmissionLedger.record_response

    def crash_on_s002_seal(self, step, submission_ref, *args, **kwargs):
        if step == 1 and submission_ref == 'S002' and kwargs.get('state') == 'completed':
            raise _SimulatedCrash('interrupted after registrations/0001.json commit, before ledger seal')
        return real_record_response(self, step, submission_ref, *args, **kwargs)

    monkeypatch.setattr(e, 'publish_registration', counted_publish_registration)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_response', crash_on_s002_seal)
    raw_s002 = bridge._encoded(dict(submission_ref='S002', arguments=register_args))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s002)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_response', real_record_response)

    reg_file = call_dir / 'registrations/0001.json'
    assert reg_file.is_file()
    assert register_calls == [1]
    row_before = ledger.get(1, 'S002')
    assert row_before is not None
    assert row_before['state'] == 'dispatched'
    assert row_before['response_json'] is None

    # Forbid re-executing publish_registration during all recovery paths.
    monkeypatch.setattr(
        e,
        'publish_registration',
        lambda *args, **kwargs: pytest.fail('Registration recovery must not re-run publish_registration'),
    )

    # First retry (same ref S002) recovers and seals completed.
    bridge._handle(server, raw_s002)
    first_recovered = c.read(server.directory / 'response.json')
    assert first_recovered['code'] == 0
    first_result = first_recovered['result']
    assert first_result['status'] == 'registered'
    assert first_result['call_id'] == call_id
    assert first_result['artifact'] == 'artifacts/model.bin'
    assert first_result['already_registered'] is False
    assert first_result['candidate_id'] == 'W001-C001/artifacts/model.bin'
    assert ledger.get(1, 'S002')['state'] == 'completed'

    # S003: exp collect runs normally and writes execution-observation.json.
    _, collect_reply = _send(server, 'S003', ['collect', '--call-id', call_id])
    assert collect_reply['code'] == 0
    assert collect_reply['result']['status'] == 'collected'
    assert (call_dir / 'execution-observation.json').is_file()

    # Retry S002 AFTER collect via BOTH same-ref retry and exp resume.
    bridge._handle(server, raw_s002)
    second_same_ref = c.read(server.directory / 'response.json')
    assert second_same_ref['code'] == 0
    assert second_same_ref['result'] == first_result

    _, resume_reply = _send(server, 'S004', ['resume', '--submission-ref', 'S002'])
    assert resume_reply['code'] == 0
    resume_result = resume_reply['result']
    assert resume_result['status'] == 'registered'
    assert resume_result['submission_ref'] == 'S002'
    assert resume_result['recovery']['attempt'] == 0
    stripped_resume = {k: v for k, v in resume_result.items() if k not in {'submission_ref', 'recovery'}}
    assert stripped_resume == first_result

    # Strictly 1 registration file and strictly 1 projected candidate.
    regs = e.call_registrations(call_dir, call_id=call_id, scope=config['scope'])
    assert len(regs) == 1
    completed_doc = c.read(call_dir / 'completed.json')
    projected = generic_results.candidates([
        dict(
            call_id=call_id,
            scope=config['scope'],
            status='known_success',
            result_protocol=e.LOCAL_RESULT_PROTOCOL,
            execution=dict(result=completed_doc['result']),
            outputs=completed_doc['outputs'],
            completed={},
            candidate_registrations=regs,
        )
    ])
    assert len(projected) == 1
    assert register_calls == [1]


# ---------------------------------------------------------------------------
# Fault Window 2: Fetch installed, interrupted before ledger seal (+ pre-link guard)
# ---------------------------------------------------------------------------


def test_fw2_fetch_installed_interrupted_before_seal_and_prelink_unrelated_file_guard(
    tmp_path, monkeypatch, execution_registry
):
    # --- Part A: os.link(staged, dest) succeeded, crash before fetches/0001.json & ledger seal ---
    root_a = _prepare_instance(tmp_path, name='fetch-installed')
    job_a = c.build_job(root_a, 1, 'W', [])
    work_a, config_a, config_path_a = _bind_attempt(root_a, 1, job_a, attempt=0)
    server_a = _make_bridge_server(root_a, 1, 0, config_path_a, config_a)
    ledger_a = submission_ledger.SubmissionLedger(server_a.ledger_path)

    payload_a = b'container imported source v1\n'
    sha_a = hashlib.sha256(payload_a).hexdigest()
    fetch_calls_a = []

    def transfer_a(source, staged_target):
        fetch_calls_a.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload_a)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload_a), sha256=sha_a)

    adapter_a = SimpleNamespace(fetch_file=transfer_a)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter_a)

    real_publish_bytes = atomic_files.publish_bytes

    def crash_before_fetch_receipt(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            raise _SimulatedCrash('interrupted after os.link(staged, dest), before fetches/0001.json')
        return real_publish_bytes(path, *args, **kwargs)

    fetch_args_a = ['fetch', '--source', '/app/model.py', '--to', 'code/imported.py']
    raw_a = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args_a))
    monkeypatch.setattr(atomic_files, 'publish_bytes', crash_before_fetch_receipt)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server_a, raw_a)
    monkeypatch.setattr(atomic_files, 'publish_bytes', real_publish_bytes)

    dest_a = work_a / 'code/imported.py'
    assert dest_a.is_file() and dest_a.read_bytes() == payload_a
    orig_ino_a = dest_a.stat().st_ino
    assert not (Path(config_a['record_dir']) / 'fetches').exists()
    row_a = ledger_a.get(1, 'S001')
    assert row_a['state'] == 'dispatched' and row_a['response_json'] is None
    assert row_a['staged_file_identity'][1] == orig_ino_a
    staged_a = Path(row_a['staged_path'])
    assert fetch_calls_a == ['/app/model.py']

    # Recovery must never contact the container adapter again.
    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Fetch recovery must not re-load adapter')
    )

    _, resume_a = _send(server_a, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_a['code'] == 0
    assert resume_a['result']['status'] == 'fetched'
    assert resume_a['result']['source'] == '/app/model.py'
    assert resume_a['result']['path'] == 'code/imported.py'
    assert resume_a['result']['sha256'] == sha_a
    assert resume_a['result']['size_bytes'] == len(payload_a)

    receipt_a = Path(config_a['record_dir']) / 'fetches/0001.json'
    assert receipt_a.is_file()
    assert c.read(receipt_a)['sha256'] == sha_a
    assert ledger_a.get(1, 'S001')['state'] == 'completed'
    assert not staged_a.exists()
    assert dest_a.stat().st_ino == orig_ino_a

    # Same-ref retry returns the exact same fetched result with transfer count still 1.
    bridge._handle(server_a, raw_a)
    retry_a = c.read(server_a.directory / 'response.json')
    assert retry_a['code'] == 0
    assert retry_a['result'] == dict(
        status='fetched',
        source='/app/model.py',
        path='code/imported.py',
        size_bytes=len(payload_a),
        sha256=sha_a,
    )
    assert fetch_calls_a == ['/app/model.py']

    # --- Part B: Pre-link crash where a different file appears at dest before recovery ---
    root_b = _prepare_instance(tmp_path, name='fetch-prelink')
    job_b = c.build_job(root_b, 1, 'W', [])
    work_b, config_b, config_path_b = _bind_attempt(root_b, 1, job_b, attempt=0)
    server_b = _make_bridge_server(root_b, 1, 0, config_path_b, config_b)
    ledger_b = submission_ledger.SubmissionLedger(server_b.ledger_path)

    payload_b = b'staged container payload\n'
    sha_b = hashlib.sha256(payload_b).hexdigest()
    fetch_calls_b = []

    def transfer_b(source, staged_target):
        fetch_calls_b.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload_b)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload_b), sha256=sha_b)

    adapter_b = SimpleNamespace(fetch_file=transfer_b)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter_b)

    real_install = e._install_container_fetch

    def crash_before_link(*args, **kwargs):
        raise _SimulatedCrash('interrupted after staging, before os.link(staged, dest)')

    fetch_args_b = ['fetch', '--source', '/app/other.py', '--to', 'code/target.py']
    raw_b = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args_b))
    monkeypatch.setattr(e, '_install_container_fetch', crash_before_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server_b, raw_b)
    monkeypatch.setattr(e, '_install_container_fetch', real_install)

    dest_b = work_b / 'code/target.py'
    assert not dest_b.exists()
    assert fetch_calls_b == ['/app/other.py']

    # An unrelated file appears at dest before recovery.
    unrelated_bytes = b'unrelated author-created content\n'
    dest_b.parent.mkdir(parents=True, exist_ok=True)
    dest_b.write_bytes(unrelated_bytes)
    unrelated_ino = dest_b.stat().st_ino

    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Pre-link recovery must not re-fetch')
    )
    assert e.recover_container_fetch(config_b, ledger_b.get(1, 'S001'), read_only=True) is None

    _, resume_b = _send(server_b, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_b['code'] != 0
    assert resume_b['result']['status'] != 'fetched'
    assert resume_b['result']['status'] == 'integrity_error'

    bridge._handle(server_b, raw_b)
    retry_b = c.read(server_b.directory / 'response.json')
    assert retry_b['code'] != 0
    assert retry_b['result']['status'] != 'fetched'
    assert retry_b['result']['status'] == 'integrity_error'

    # Unrelated file at dest was never overwritten and no receipt was published.
    assert dest_b.read_bytes() == unrelated_bytes
    assert dest_b.stat().st_ino == unrelated_ino
    assert not (Path(config_b['record_dir']) / 'fetches').exists()
    assert ledger_b.get(1, 'S001')['state'] == 'dispatched'
    assert fetch_calls_b == ['/app/other.py']


# ---------------------------------------------------------------------------
# Fault Window 3: Fetch installed, dest replaced with IDENTICAL-CONTENT new file
# ---------------------------------------------------------------------------


def test_fw3_fetch_destination_replaced_with_identical_content_refused(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    payload = b'identical content negative control bytes\n'
    expected_sha256 = hashlib.sha256(payload).hexdigest()
    fetch_calls = []

    def transfer(source, staged_target):
        fetch_calls.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload), sha256=expected_sha256)

    adapter = SimpleNamespace(fetch_file=transfer)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter)

    real_publish_bytes = atomic_files.publish_bytes

    def crash_before_receipt(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            raise _SimulatedCrash('interrupted after os.link, before fetches/0001.json')
        return real_publish_bytes(path, *args, **kwargs)

    fetch_args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args))
    monkeypatch.setattr(atomic_files, 'publish_bytes', crash_before_receipt)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(atomic_files, 'publish_bytes', real_publish_bytes)

    dest = work / 'code/model.py'
    orig_ino = dest.stat().st_ino
    assert dest.read_bytes() == payload
    assert not (Path(config['record_dir']) / 'fetches').exists()

    # Replace dest with a brand-new inode carrying the EXACT SAME BYTES & SHA-256.
    replacement = dest.parent / '.replacement-same-bytes'
    replacement.write_bytes(payload)
    replacement.chmod(0o644)
    replacement_ino = replacement.stat().st_ino
    assert replacement_ino != orig_ino
    os.replace(replacement, dest)
    assert dest.stat().st_ino == replacement_ino != orig_ino
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == expected_sha256

    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Negative-control recovery must not re-fetch')
    )

    # Both read-only inspection and write recovery must refuse to adopt the replacement.
    row = ledger.get(1, 'S001')
    assert e.recover_container_fetch(config, row, read_only=True) is None
    with pytest.raises(e.IntegrityError, match='changed'):
        e.recover_container_fetch(config, row, same_attempt=True, read_only=False)

    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] != 0
    assert resume_reply['result']['status'] != 'fetched'
    assert resume_reply['result']['status'] == 'integrity_error'

    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] != 0
    assert retry_reply['result']['status'] != 'fetched'
    assert retry_reply['result']['status'] == 'integrity_error'

    assert not (Path(config['record_dir']) / 'fetches').exists()
    assert ledger.get(1, 'S001')['state'] == 'dispatched'
    assert dest.stat().st_ino == replacement_ino
    assert dest.read_bytes() == payload
    assert fetch_calls == ['/app/model.py']


# ---------------------------------------------------------------------------
# Fault Window 4: Two different W steps both submit S001, cross-attempt recovery
# ---------------------------------------------------------------------------


def test_fw4_two_w_steps_submit_s001_cross_attempt_recovery_without_crosstalk(
    tmp_path, monkeypatch, execution_registry
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))

    # Step 1 (W), Attempt 0 submits S001.
    job1 = c.build_job(root, 1, 'W', [])
    work1, config1_a0, config_path1 = _bind_attempt(root, 1, job1, attempt=0)
    (work1 / 'artifacts').mkdir(exist_ok=True)
    (work1 / 'artifacts/step1.txt').write_text('step 1 evidence\n', encoding='utf-8')
    server1_a0 = _make_bridge_server(root, 1, 0, config_path1, config1_a0)
    s1_args = ['memo', '--kind', 'finding', '--ref', 'artifacts/step1.txt', '--text', 'Step 1 unique finding']
    raw_s1, reply1_a0 = _send(server1_a0, 'S001', s1_args)
    assert reply1_a0['code'] == 0
    assert reply1_a0['result']['status'] == 'memo_recorded'
    assert reply1_a0['result']['kind'] == 'finding'
    assert reply1_a0['result']['refs'] == ['artifacts/step1.txt']

    # Restart Step 1 into Attempt 1, then seal Step 1 so the instance can advance to Step 3.
    _, config1_a1, config_path1 = _bind_attempt(root, 1, job1, attempt=1)
    server1_a1 = _make_bridge_server(root, 1, 1, config_path1, config1_a1)
    _seal_w_step(
        root,
        1,
        dict(scientific_result='Step 1 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
        attempt=1,
    )

    # Step 2 (W) quick intermediate sealed step so the second target W step is Step 3.
    job2 = c.build_job(root, 2, 'W', [1])
    _bind_attempt(root, 2, job2, attempt=0)
    _seal_w_step(
        root,
        2,
        dict(scientific_result='Step 2 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
    )

    # Step 3 (W), Attempt 0 ALSO submits S001 in the exact same instance SQLite ledger.
    job3 = c.build_job(root, 3, 'W', [2])
    work3, config3_a0, config_path3 = _bind_attempt(root, 3, job3, attempt=0)
    (work3 / 'artifacts').mkdir(exist_ok=True)
    (work3 / 'artifacts/step3.txt').write_text('step 3 evidence\n', encoding='utf-8')
    server3_a0 = _make_bridge_server(root, 3, 0, config_path3, config3_a0)
    s3_args = ['memo', '--kind', 'open', '--ref', 'artifacts/step3.txt', '--text', 'Step 3 unique open question']
    raw_s3, reply3_a0 = _send(server3_a0, 'S001', s3_args)
    assert reply3_a0['code'] == 0
    assert reply3_a0['result']['status'] == 'memo_recorded'
    assert reply3_a0['result']['kind'] == 'open'
    assert reply3_a0['result']['refs'] == ['artifacts/step3.txt']

    # Restart Step 3 into Attempt 1.
    _, config3_a1, config_path3 = _bind_attempt(root, 3, job3, attempt=1)
    server3_a1 = _make_bridge_server(root, 3, 1, config_path3, config3_a1)

    # Both (step=1, S001) and (step=3, S001) coexist cleanly with distinct monotonic submission_seq.
    row1 = ledger.get(1, 'S001')
    row3 = ledger.get(3, 'S001')
    assert row1 is not None and row3 is not None
    assert row1['step'] == 1 and row3['step'] == 3
    assert row1['submission_ref'] == 'S001' and row3['submission_ref'] == 'S001'
    assert row1['original_attempt'] == 0 and row3['original_attempt'] == 0
    assert row1['submission_seq'] < row3['submission_seq']
    assert row1['result_ref']['path'] != row3['result_ref']['path']

    # Forbid re-executing e.main during cross-attempt recovery.
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Cross-attempt recovery must not redispatch'))

    # Step 1 Attempt 1 recovers Step 1's exact S001 (original_attempt=0), zero cross-talk.
    _, resume1 = _send(server1_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume1['code'] == 0
    assert resume1['result']['status'] == 'memo_recorded'
    assert resume1['result']['memo_id'] == 'M001'
    assert resume1['result']['kind'] == 'finding'
    assert resume1['result']['refs'] == ['artifacts/step1.txt']
    assert resume1['result']['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=False,
        same_turn_wait=False,
    )

    # Step 3 Attempt 1 recovers Step 3's exact S001 (original_attempt=0), zero cross-talk.
    _, resume3 = _send(server3_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume3['code'] == 0
    assert resume3['result']['status'] == 'memo_recorded'
    assert resume3['result']['memo_id'] == 'M001'
    assert resume3['result']['kind'] == 'open'
    assert resume3['result']['refs'] == ['artifacts/step3.txt']
    assert resume3['result']['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=False,
        same_turn_wait=False,
    )

    # Same-ref retry on each Attempt 1 also stays strictly scoped to its own step.
    bridge._handle(server1_a1, raw_s1)
    assert c.read(server1_a1.directory / 'response.json')['result']['refs'] == ['artifacts/step1.txt']
    bridge._handle(server3_a1, raw_s3)
    assert c.read(server3_a1.directory / 'response.json')['result']['refs'] == ['artifacts/step3.txt']

    assert [r['step'] for r in ledger.list_for_step(1)] == [1, 1]
    assert [r['step'] for r in ledger.list_for_step(3)] == [3, 3]


# ---------------------------------------------------------------------------
# Fault Window 5: memo and research-declare interrupted after publication
# ---------------------------------------------------------------------------


@pytest.fixture
def interrupted_publication(tmp_path, monkeypatch, execution_registry, command):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    _, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    record_dir = Path(config['record_dir'])

    arguments = (
        ['memo', '--kind', 'next', '--text', 'Inspect boundary condition next']
        if command == 'memo'
        else ['research-declare', '--declare', 'alpha', '--question', 'Does alpha improve convergence?']
    )

    # Interrupt immediately after staged os.link commits memos/M001.json or
    # research/000001.json (before research.json head update and ledger seal).
    real_link = e.os.link

    def crash_after_staged_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name in {'memos', 'research'}:
            raise _SimulatedCrash(f'interrupted right after os.link to {dst}')

    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=arguments))
    monkeypatch.setattr(e.os, 'link', crash_after_staged_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(e.os, 'link', real_link)

    row_before = ledger.get(1, 'S001')
    assert row_before is not None
    assert row_before['state'] == 'dispatched'
    assert row_before['response_json'] is None
    staged_path = Path(row_before['staged_path'])
    if command == 'memo':
        assert (record_dir / 'memos/M001.json').is_file()
    else:
        assert (record_dir / 'research/000001.json').is_file()
        assert not (record_dir / 'research.json').exists()
    return server, ledger, raw_s001, staged_path


@pytest.mark.parametrize('command', ['memo', 'research-declare'])
def test_fw5_memo_and_research_declare_interrupted_after_publication(
    interrupted_publication, monkeypatch, command
):
    server, ledger, raw_s001, staged_path = interrupted_publication
    record_dir = Path(server.configuration['record_dir'])

    # Forbid re-executing e.main during recovery.
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail(f'Recovered {command} must not redispatch'))

    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] == 0
    result = resume_reply['result']
    if command == 'memo':
        assert result['status'] == 'memo_recorded'
        assert result['memo_id'] == 'M001'
        assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    else:
        assert result['status'] == 'research_declared'
        assert result['mechanism_ref'] == 'w001.alpha'
        assert result['research']['revision'] == 1
        assert (record_dir / 'research.json').is_file()
        assert c.read(record_dir / 'research.json')['revision'] == 1
        assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json']

    assert ledger.get(1, 'S001')['state'] == 'completed'
    assert not staged_path.exists()

    # Same-ref retry returns identical publication with zero duplicate files.
    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 0
    if command == 'memo':
        assert retry_reply['result']['memo_id'] == 'M001'
        assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    else:
        assert retry_reply['result']['research']['revision'] == 1
        assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json']


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Fresh macOS bridge interpreter')
@pytest.mark.parametrize('command', ['memo', 'research-declare'])
def test_mac_bridge_settles_interrupted_publication_before_ready(interrupted_publication, command):
    server, ledger, raw, staged = interrupted_publication
    record_dir = Path(server.configuration['record_dir'])
    original = record_dir / ('memos/M001.json' if command == 'memo' else 'research/000001.json')
    assert staged.samefile(original)
    proof = e.proof(original)
    bridge._publish(server.directory / 'submit.json', raw)
    with bridge.serve(server.directory, server.config_path, server.work,
                      launch=bridge.mac_launcher('local_execution:command')) as directory:
        # Inspect immediately, before a client request can repair the missing acknowledgement.
        row = ledger.get(1, 'S001')
        assert row['state'] == 'completed' and not staged.exists()
        reply = c.read(directory / 'response.json')
        assert reply['request'] == json.loads(raw) and reply['code'] == 0
        assert reply['result'] == row['response']
        if command == 'research-declare':
            assert c.read(record_dir / 'research.json')['revision'] == 1
        code, result = _run_exp_cli(directory, ['resume', '--submission-ref', 'S001'])
        assert code == 0 and result['status'] == row['response']['status']
        if command == 'memo':
            assert result['memo_id'] == 'M001'
        else:
            assert result['mechanism_ref'] == 'w001.alpha'
    assert list(original.parent.iterdir()) == [original]
    assert e.proof(original) == proof


# ---------------------------------------------------------------------------
# Fault Window 6: Native process restart, cross-attempt recovery preserving budget & call_id
# ---------------------------------------------------------------------------


def test_fw6_native_restart_cross_attempt_recovery_preserves_budget_and_call_id(
    tmp_path, execution_registry, fixed_code
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job, attempt=0)

    launches = []

    def tracked_launch(cfg, accepted, command, cwd):
        launches.append(accepted['call_id'])
        return _local_launch(cfg, accepted, command, cwd)

    server_a0 = _make_bridge_server(root, 1, 0, config_path, config0, launch=tracked_launch)
    ledger = submission_ledger.SubmissionLedger(server_a0.ledger_path)

    script = work / 'code/sim.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts/out.txt").write_text("measured-once\\n", encoding="utf-8")\n',
        encoding='utf-8',
    )

    run_args = [
        'run',
        '--experiment-dir', 'experiments/run1',
        '--script', 'code/sim.py',
        '--declare', 'm1',
        '--question', 'Measure output once',
        '--criterion', 'Keep observed output',
        '--retain', 'artifacts/out.txt',
    ]
    raw_s001, run_reply = _send(server_a0, 'S001', run_args)
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    assert launches == [call_id]
    assert len(e.Records(config0).calls()) == 1

    # Simulate native process restart into Attempt 1 with consumed Attempt 0 budget.
    prior_meter = dict(input_tokens=300, cached_input_tokens=50, output_tokens=75)
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1, prior_meter=prior_meter)

    usage_before = native.usage(root)
    budget_head_before = accepted_budget.read(root)
    ledger_files_before = {p.name: p.read_bytes() for p in (root / 'control-ledger').iterdir()}
    assert usage_before['observed_tokens'] > 0
    assert budget_head_before['dispatch_count'] == 2
    assert budget_head_before['continuation_count'] == 1

    def forbid_launch(*args, **kwargs):
        pytest.fail('Attempt 1 recovery must never launch a second execution')

    server_a1 = _make_bridge_server(root, 1, 1, config_path, config1, launch=forbid_launch)

    # Attempt 1 recovers S001 via exp resume --submission-ref S001.
    _, resume_reply = _send(server_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    resume_result = resume_reply['result']
    assert resume_result['call_id'] == call_id
    assert resume_result['submission_ref'] == 'S001'
    assert resume_result['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=True,
        same_turn_wait=False,
    )
    assert resume_result['handoff']['action'] == 'reconcile_or_stop'
    assert resume_result['handoff']['call_id'] == call_id

    # Attempt 1 same-ref retry of S001 also preserves original call_id without replay.
    bridge._handle(server_a1, raw_s001)
    retry_reply = c.read(server_a1.directory / 'response.json')
    assert retry_reply['result']['call_id'] == call_id

    # Original ledger row retains original_attempt=0 and bound call_id.
    row = ledger.get(1, 'S001')
    assert row['original_attempt'] == 0
    assert row['call_id'] == call_id

    # Explicit reconcile on Attempt 1 observes the original completed call without launching.
    _, reconcile_reply = _send(server_a1, 'S003', ['reconcile', '--call-id', call_id])
    assert reconcile_reply['code'] == 0
    assert reconcile_reply['result']['call_id'] == call_id
    assert reconcile_reply['result']['status'] == 'known_success'

    # Strictly 1 execution launched and exact consumed budget ledger preserved.
    assert launches == [call_id]
    assert len(e.Records(config1).calls()) == 1
    assert native.usage(root) == usage_before
    assert accepted_budget.read(root)['dispatch_count'] == budget_head_before['dispatch_count']
    assert accepted_budget.read(root)['continuation_count'] == budget_head_before['continuation_count']
    assert {p.name: p.read_bytes() for p in (root / 'control-ledger').iterdir()} == ledger_files_before


# ---------------------------------------------------------------------------
# Fault Window 7: External acceptance temporarily unknown -> pending reconciliation
# ---------------------------------------------------------------------------


def test_candidate_label_conflict_preserves_success_and_resume_receipt(
    tmp_path, monkeypatch, execution_registry
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job)
    launches = []

    def tracked_launch(config, accepted, command, cwd):
        launches.append(accepted['call_id'])
        return _local_launch(config, accepted, command, cwd)

    server0 = _make_bridge_server(root, 1, 0, config_path, config0, launch=tracked_launch)
    script = work / 'code/candidates.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    original_candidate = dict(artifact='artifacts/reference.bin', label='reference')
    compatible_candidate = dict(artifact='artifacts/neighbor.bin', label='neighbor', metric='score')
    declaration = dict(
        version=1,
        metrics=[dict(name='score', value=0.5, direction='max')],
        outputs=[dict(path='artifacts/reference.bin'), dict(path='artifacts/neighbor.bin')],
        candidates=[original_candidate, compatible_candidate],
    )
    raw_result = json.dumps(declaration)
    script.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts/reference.bin").write_bytes(b"reference-original")\n'
        'pathlib.Path("artifacts/neighbor.bin").write_bytes(b"neighbor-original")\n'
        f'pathlib.Path("artifacts/result.json").write_text({raw_result!r})\n',
        encoding='utf-8',
    )
    _, run_reply = _send(server0, 'S001', [
        'run', '--experiment-dir', 'experiments/conflict', '--script', 'code/candidates.py',
        '--declare', 'reference', '--question', 'Measure the reference once',
        '--criterion', 'Retain both measured outputs',
        '--register', 'artifacts/reference.bin', '--candidate-label', 'faster',
        '--candidate-metric', 'score',
    ])
    run = run_reply['result']
    call_id = run['call_id']
    directory = e.Records(config0).directory(call_id)
    completed = c.read(directory / 'completed.json')
    # A rejected label must not leave a partially applied metric on this member.
    assert completed['result']['candidates'] == [original_candidate, compatible_candidate]
    assert run_reply['code'] == 1
    assert run['status'] == run['execution_status'] == completed['status'] == 'known_success'
    assert completed['returncode'] == run['returncode'] == 0
    registration = run['registration']
    assert registration['status'] == 'incomplete'
    assert registration['requested_count'] == 1 and registration['registered_count'] == 0
    assert registration['terminal_data'] == 'available'
    assert registration['missing_artifacts'] == ['artifacts/reference.bin']
    assert any(row['artifact'] == 'artifacts/reference.bin' and row['code'] == 'label_conflict'
               for row in registration['conflicts'])
    retained = {item['name']: Path(item['path']) for item in completed['outputs']}
    frozen = {path: path.read_bytes() for path in (directory / 'completed.json',
        directory / 'execution-observation.json', retained['result.json'],
        retained['reference.bin'], retained['neighbor.bin'])}
    assert retained['result.json'].read_text() == raw_result

    for index, command in enumerate(('query', 'collect', 'reconcile'), 2):
        _, reply = _send(server0, f'S{index:03d}', [command, '--call-id', call_id])
        assert reply['code'] == 0
        assert reply['result']['execution_status'] == 'known_success'
        assert reply['result']['registration'] == registration

    # Matching the sealed script declaration is idempotent; changing it is refused.
    _, matching = _send(server0, 'S005', [
        'register', '--call-id', call_id, '--artifact', 'artifacts/reference.bin',
        '--label', 'reference',
    ])
    assert matching['code'] == 0 and matching['result']['already_registered'] is True
    _, conflicting = _send(server0, 'S006', [
        'register', '--call-id', call_id, '--artifact', 'artifacts/reference.bin',
        '--label', 'faster', '--metric', 'score',
    ])
    assert conflicting['code'] == 2 and conflicting['result']['error'] == 'label_conflict'
    _, sealed_metric = _send(server0, 'S007', [
        'register', '--call-id', call_id, '--artifact', 'artifacts/reference.bin',
        '--label', 'reference', '--metric', 'score',
    ])
    assert sealed_metric['code'] == 2 and sealed_metric['result']['error'] == 'metric_conflict'
    assert e.call_registrations(directory, call_id=call_id, scope=config0['scope']) == []

    pending_calls = []
    pending_cache = bridge._pending_cache

    def tracked_pending_cache(response, calls):
        pending_calls.append(response)
        return pending_cache(response, calls)

    monkeypatch.setattr(bridge, '_pending_cache', tracked_pending_cache)
    _, same_attempt = _send(server0, 'S008', ['resume', '--submission-ref', 'S001'])
    assert same_attempt['result']['registration'] == registration
    assert same_attempt['result']['execution_status'] == 'known_success'
    assert same_attempt['result']['recovery']['attempt'] == 0
    assert same_attempt['result']['recovery']['current_attempt_match'] is True

    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    usage_before = native.usage(root)
    control_before = {path.name: path.read_bytes() for path in (root / 'control-ledger').iterdir()}

    def forbid_launch(*args, **kwargs):
        pytest.fail('Candidate reconciliation must not execute the script again')

    server1 = _make_bridge_server(root, 1, 1, config_path, config1, launch=forbid_launch)
    for ref in ('S009', 'S010'):
        hits_before = len(pending_calls)
        _, resumed = _send(server1, ref, ['resume', '--submission-ref', 'S001'])
        assert len(pending_calls) > hits_before
        assert resumed['code'] == 2 and resumed['result']['status'] == 'unknown'
        assert resumed['result']['registration'] == registration
        assert resumed['result']['execution_status'] == 'known_success'
        assert resumed['result']['call_id'] == call_id
        assert resumed['result']['recovery']['attempt'] == 0
        assert resumed['result']['recovery']['current_attempt_match'] is False
        assert resumed['result']['handoff']['action'] == 'reconcile_or_stop'

    assert launches == [call_id] and len(e.Records(config1).calls()) == 1
    assert native.usage(root) == usage_before
    assert {path.name: path.read_bytes() for path in (root / 'control-ledger').iterdir()} == control_before
    assert {path: path.read_bytes() for path in frozen} == frozen


@pytest.mark.parametrize('failure_mode', ['transport_error', 'crash_in_submit'])
def test_fw7_external_acceptance_temporarily_unknown_stays_pending_reconciliation(
    tmp_path, monkeypatch, remote_registry, fixed_code, failure_mode
):
    root = _prepare_instance(
        tmp_path,
        experiment_mode='local',
        execution_config=dict(executor='remote_execution:fixture', configuration=dict(max_seconds=60)),
    )
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(
        root,
        1,
        job,
        attempt=0,
        executor='remote_execution:fixture',
        exec_config=dict(max_seconds=60),
    )
    server = _make_bridge_server(root, 1, 0, config_path, config, launch=lambda *args: pytest.fail('remote only'))
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    payload_file = work / 'code/payload.json'
    payload_file.parent.mkdir(parents=True, exist_ok=True)
    payload_file.write_text(json.dumps(dict(message='remote-original')), encoding='utf-8')

    external_submits = []
    observed_pre_submit_row = {}

    def uncertain_submit(self, descriptor):
        # Verify call_id is ALREADY durably bound in state='dispatched' in SQLite
        # before entering the external provider call (no open write transaction).
        row_at_submit = ledger.get(1, 'S001', read_only=True)
        observed_pre_submit_row['row'] = row_at_submit
        external_submits.append(descriptor.name)
        if failure_mode == 'crash_in_submit':
            raise _SimulatedCrash('process terminated while awaiting external submit ack')
        raise RuntimeError('Uncertain provider transport timeout after dispatch')

    monkeypatch.setattr(DifferentExternalIdentity, 'submit', uncertain_submit)

    run_args = [
        'run',
        '--payload', 'code/payload.json',
        '--new-plan',
        '--declare', 'ext1',
        '--question', 'Submit external trial',
        '--criterion', 'Reconcile if outcome uncertain',
    ]
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=run_args))

    if failure_mode == 'crash_in_submit':
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw_s001)
    else:
        bridge._handle(server, raw_s001)
        first_reply = c.read(server.directory / 'response.json')
        assert first_reply['code'] == 2
        assert first_reply['result']['status'] == 'unknown'

    assert len(external_submits) == 1
    call_id = external_submits[0]

    # Pre-submit ledger binding verified.
    assert observed_pre_submit_row['row'] is not None
    assert observed_pre_submit_row['row']['state'] == 'dispatched'
    assert observed_pre_submit_row['row']['call_id'] == call_id

    row_after = ledger.get(1, 'S001')
    assert row_after['call_id'] == call_id
    assert row_after['state'] == ('dispatched' if failure_mode == 'crash_in_submit' else 'unknown')

    # Same-ref retry reports unknown / pending reconciliation with original call_id; submit count == 1.
    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 2
    assert retry_reply['result']['status'] == 'unknown'
    assert retry_reply['result']['call_id'] == call_id
    assert retry_reply['result']['handoff']['action'] == 'reconcile_or_stop'
    assert external_submits == [call_id]

    # exp resume --submission-ref S001 reports unknown / pending reconciliation with original call_id.
    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] == 2
    assert resume_reply['result']['status'] == 'unknown'
    assert resume_reply['result']['call_id'] == call_id
    assert resume_reply['result']['submission_ref'] == 'S001'
    assert resume_reply['result']['handoff']['action'] == 'reconcile_or_stop'
    assert external_submits == [call_id]


# ---------------------------------------------------------------------------
# Batch B: Preparation identity and canonical root recovery regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('prepare_error', [ValueError, OSError, e.IntegrityError, None],
    ids=['parse-error', 'io-error', 'integrity-error', 'host-metadata-integrity-error'])
def test_fw7_external_prepare_failure_keeps_original_identity_and_classification(
    tmp_path, monkeypatch, remote_registry, fixed_code, prepare_error
):
    root = _prepare_instance(
        tmp_path,
        execution_config=dict(executor='remote_execution:fixture', configuration=dict(max_seconds=60)),
    )
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(
        root, 1, job, executor='remote_execution:fixture', exec_config=dict(max_seconds=60),
    )
    server = _make_bridge_server(
        root, 1, 0, config_path, config, launch=lambda *args: pytest.fail('remote only'),
    )
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    payload = work / 'code/payload.json'
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text(json.dumps(dict(message='prepare-effect-once')), encoding='utf-8')
    prepare_effects = []
    submit_calls = []
    bound_before_effect = []
    original_prepare = DifferentExternalIdentity.prepare

    def prepare_then_fail(self, descriptor, **kwargs):
        bound_before_effect.append(ledger.get(1, 'S001'))
        # Simulate the provider effect before parsing/IO fails, or return its
        # real preparation before exercising the host-owned metadata guard.
        prepare_effects.append(descriptor.name)
        if prepare_error is None:
            return original_prepare(self, descriptor, **kwargs)
        raise prepare_error('Provider effect happened before the preparation response failed')

    def forbidden_submit(self, descriptor):
        submit_calls.append(descriptor.name)
        pytest.fail('A failed original preparation must not reach submit')

    monkeypatch.setattr(DifferentExternalIdentity, 'prepare', prepare_then_fail)
    monkeypatch.setattr(DifferentExternalIdentity, 'submit', forbidden_submit)
    if prepare_error is None:
        monkeypatch.setattr(DifferentExternalIdentity, 'acceptance_metadata',
            lambda *args, **kwargs: dict(execution_research_deadline=dict(at_boottime=1)))
    run_args = [
        'run', '--payload', 'code/payload.json', '--new-plan', '--declare', 'prepare1',
        '--question', 'Prepare one external trial', '--criterion', 'Reconcile the original effect',
    ]
    raw, first = _send(server, 'S001', run_args)
    assert len(prepare_effects) == 1
    call_id = prepare_effects[0]
    assert bound_before_effect[0]['call_id'] == call_id
    assert bound_before_effect[0]['state'] == 'dispatched'
    assert e.Records(config).calls() == []
    assert not (Path(config['record_dir']) / 'calls' / call_id).exists()

    hard_error = prepare_error in (e.IntegrityError, None)
    expected_code, expected_status = (3, 'integrity_error') if hard_error else (2, 'unknown')
    assert first['code'] == expected_code
    assert first['result']['status'] == expected_status
    assert first['result']['call_id'] == call_id
    assert first['result']['handoff']['action'] == 'reconcile_or_stop'
    row = ledger.get(1, 'S001')
    assert row['state'] == expected_status
    assert row['call_id'] == call_id
    assert row['response']['call_id'] == call_id
    # The bridge's evidence collector must accept an original ledger binding
    # even though no accepted.json or preparation snapshot can be read.
    bridge._response_calls(server, first['request'], first, set())
    original = row

    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, lookup = _send(server, 'S002', ['lookup', '--call-id', call_id])
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    for reply in (retry, lookup, resumed):
        assert reply['code'] == expected_code
        assert reply['result']['status'] == expected_status
        assert reply['result']['call_id'] == call_id
        assert reply['result']['handoff']['action'] == 'reconcile_or_stop'
        if hard_error:
            assert reply['result']['diagnostic'] == first['result']['diagnostic']
    assert resumed['result']['submission_ref'] == 'S001'
    assert ledger.get(1, 'S001') == original
    assert prepare_effects == [call_id]
    assert submit_calls == []


def test_fw7_external_result_identity_mismatch_keeps_exact_original_integrity_receipt(
    tmp_path, monkeypatch, remote_registry, fixed_code
):
    root = _prepare_instance(tmp_path, execution_config=dict(
        executor='remote_execution:fixture', configuration=dict(max_seconds=60)))
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []),
        executor='remote_execution:fixture', exec_config=dict(max_seconds=60))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    payload = work / 'code/payload.json'
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text('{"message":"original"}', encoding='utf-8')
    submissions = []
    original_submit = DifferentExternalIdentity.submit
    original_result = DifferentExternalIdentity.result

    def submit(self, descriptor):
        submissions.append(descriptor.name)
        return original_submit(self, descriptor)

    def wrong_result(self, call_id):
        return dict(original_result(self, call_id), call_id='0001-wrong-original')

    monkeypatch.setattr(DifferentExternalIdentity, 'submit', submit)
    monkeypatch.setattr(DifferentExternalIdentity, 'result', wrong_result)
    monkeypatch.setattr(e, 'record_observation', lambda *args, **kwargs: None)
    raw, first = _send(server, 'S001', [
        'run', '--payload', 'code/payload.json', '--new-plan', '--declare', 'identity1',
        '--question', 'Preserve exact result identity', '--criterion', 'Reject a mismatched original',
    ])
    assert len(submissions) == 1
    call_id = submissions[0]
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    original = ledger.get(1, 'S001')
    assert original['state'] == 'integrity_error'
    assert original['call_id'] == call_id
    directory = e.Records(config).directory(call_id)
    originals_before = {name: (directory / name).read_bytes()
        for name in ('accepted.json', 'completed.json', 'submission.json')}
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, lookup = _send(server, 'S002', ['lookup', '--call-id', call_id])
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    for reply in (first, retry, lookup, resumed):
        assert reply['code'] == 3
        assert reply['result']['status'] == 'integrity_error'
        assert reply['result']['call_id'] == call_id
        assert reply['result']['diagnostic'] == first['result']['diagnostic']
    assert ledger.get(1, 'S001') == original
    assert submissions == [call_id]
    assert {name: (directory / name).read_bytes() for name in originals_before} == originals_before
    replacement = directory / 'replacement-completed.json'
    replacement.write_bytes(originals_before['completed.json'])
    replacement.replace(directory / 'completed.json')
    with pytest.raises(e.IntegrityError, match='original call changed'):
        bridge._resolve_submission_internal(ledger, original, config=config, work=work, attempt=0,
            config_sha256=submission_ledger.canonical_sha256(config), read_only=True)
    _, changed_lookup = _send(server, 'S004', ['lookup', '--call-id', call_id])
    assert changed_lookup['code'] == 3
    assert changed_lookup['result']['status'] == 'integrity_error'
    assert ledger.get(1, 'S001') == original
    assert submissions == [call_id]


def test_fw6_unpublished_binding_does_not_take_published_short_call_handle(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    code = work / 'code'
    code.mkdir(parents=True, exist_ok=True)
    (code / 'unpublished.py').write_text('raise AssertionError("never execute")\n', encoding='utf-8')
    (code / 'published.py').write_text(
        'from pathlib import Path\nPath("artifacts/report.txt").write_bytes(b"original report")\n',
        encoding='utf-8')
    original_publish = instance_archive._publish

    def interrupted(source, destination):
        if Path(destination).parent == Path(config['record_dir']) / 'calls':
            raise _SimulatedCrash('Interrupted before publication')
        return original_publish(source, destination)

    def run_arguments(name):
        return ['run', '--experiment-dir', 'experiments/' + name, '--script', 'code/' + name + '.py',
            '--declare', name, '--question', 'Observe ' + name, '--criterion', 'Preserve exact originals']

    with monkeypatch.context() as patch:
        patch.setattr(instance_archive, '_publish', interrupted)
        patch.setattr(e, 'uuid', SimpleNamespace(uuid4=lambda: SimpleNamespace(hex='0' * 32)))
        with pytest.raises(_SimulatedCrash):
            _send(server, 'S001', run_arguments('unpublished'))
    unpublished = ledger.get(1, 'S001')['call_id']
    _, unaccepted = _send(server, 'S002', ['lookup', '--call-id', unpublished])
    assert unaccepted['result']['status'] == 'known_not_started'
    _, published = _send(server, 'S003', [*run_arguments('published'), '--retain', 'artifacts/report.txt'])
    assert published['code'] == 0
    call_id = published['result']['call_id']
    assert call_id != unpublished
    assert e.resolve_call_id(e.Records(config), 'C001') == call_id
    call_directory = e.Records(config).directory(call_id)
    original_bytes = {name: (call_directory / name).read_bytes()
        for name in ('accepted.json', 'completed.json', 'execution-observation.json')}
    raw, short = _send(server, 'S004', ['query', '--call-id', 'C001'])
    short_receipt = ledger.get(1, 'S004')
    assert [call['call_id'] for call in short_receipt['result_ref']['calls']] == [call_id]
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, exact = _send(server, 'S005', ['query', '--call-id', call_id])
    for reply in (short, retry, exact):
        assert reply['code'] == 0
        assert reply['result']['handoff']['call_id'] == call_id
    assert ledger.get(1, 'S004') == short_receipt
    _, recovered = _send(server, 'S006', ['resume', '--submission-ref', 'S001'])
    _, exact_unpublished = _send(server, 'S007', ['lookup', '--call-id', unpublished])
    for reply in (recovered, exact_unpublished):
        assert reply['code'] == 2
        assert reply['result']['status'] == 'known_not_started'
        assert reply['result']['call_id'] == unpublished
    assert {name: (call_directory / name).read_bytes() for name in original_bytes} == original_bytes


def test_fw4_caller_error_resume_chain_keeps_root_and_correction_across_attempts(
    tmp_path, monkeypatch, execution_registry
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True,
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    _, config0, config_path = _bind_attempt(root, 1, job)
    server0 = _make_bridge_server(root, 1, 0, config_path, config0)
    ledger = submission_ledger.SubmissionLedger(server0.ledger_path)
    _, refused = _send(server0, 'S001', ['run', '--script', 'code/missing.py'])
    original = refused['result']
    assert refused['code'] == 2
    assert original['status'] == 'caller_error'
    assert original['accepted'] is False
    assert original['handoff']['action'] == 'correct_request'
    assert ledger.get(1, 'S001')['call_id'] is None
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Resuming a denial must not redispatch'))

    _, first = _send(server0, 'S002', ['resume', '--submission-ref', 'S001'])
    _, second = _send(server0, 'S003', ['resume', '--submission-ref', 'S002'])
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    assert submission_ledger.canonical_sha256(config1) != submission_ledger.canonical_sha256(config0)
    server1 = _make_bridge_server(root, 1, 1, config_path, config1)
    _, continued = _send(server1, 'S004', ['resume', '--submission-ref', 'S003'])

    for reply in (first, second, continued):
        result = reply['result']
        assert reply['code'] == 2
        assert result['status'] == 'caller_error'
        assert result['accepted'] is False
        assert result['error'] == original['error']
        assert result['note'] == original['note']
        assert result['handoff'] == original['handoff']
        assert result['submission_ref'] == 'S001'
        assert result['recovery']['submission_ref'] == 'S001'
        assert result['recovery']['attempt'] == 0
        assert result['recovery']['original_call_bound'] is False
    assert continued['result']['recovery']['current_attempt_match'] is False
    for ref in ('S002', 'S003', 'S004'):
        assert ledger.get(1, ref)['result_ref'] == dict(
            kind='resume', target_ref='S001', origin_attempt=0,
        )
    assert ledger.get(1, 'S001')['state'] == 'caller_error'
    assert e.Records(config1).calls() == []

    # Another valid attempt configuration cannot replace the root's exact hash.
    with sqlite3.connect(str(server0.ledger_path)) as connection:
        connection.execute(
            'UPDATE submissions SET config_sha256 = ? WHERE step = 1 AND submission_ref = ?',
            (submission_ledger.canonical_sha256(config1), 'S001'),
        )
    _, changed_root = _send(server1, 'S005', ['resume', '--submission-ref', 'S001'])
    assert changed_root['code'] == 3
    assert changed_root['result']['status'] == 'integrity_error'
    with sqlite3.connect(str(server0.ledger_path)) as connection:
        connection.execute(
            'UPDATE submissions SET config_sha256 = ? WHERE step = 1 AND submission_ref = ?',
            (submission_ledger.canonical_sha256(config0), 'S001'),
        )
    outside_scope = dict(config1, scope=dict(config1['scope'], step=2))
    with pytest.raises(e.IntegrityError, match='original task'):
        bridge._resolve_submission_internal(
            ledger, ledger.get(1, 'S001'), config=outside_scope,
            work=server1.work, attempt=1,
            config_sha256=submission_ledger.canonical_sha256(outside_scope),
            read_only=True, for_resume=True,
        )


@pytest.mark.parametrize('first_recovery', ['retry-first', 'lookup-first'])
def test_fw6_local_bound_before_publish_recovers_known_not_started_without_relaunch(
    tmp_path, monkeypatch, execution_registry, fixed_code, first_recovery
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True,
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job)
    forbid_launch = lambda *args: pytest.fail('An unpublished Local call must never launch during recovery')
    server0 = _make_bridge_server(root, 1, 0, config_path, config0, launch=forbid_launch)
    ledger = submission_ledger.SubmissionLedger(server0.ledger_path)
    script = work / 'code/unpublished.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise RuntimeError("must never execute")\n', encoding='utf-8')
    publication_attempts = []
    bound_before_publication = []
    real_publish = instance_archive._publish

    def crash_before_call_publication(source, destination):
        if Path(destination).parent == Path(config0['record_dir']) / 'calls':
            publication_attempts.append(Path(destination).name)
            bound_before_publication.append(ledger.get(1, 'S001'))
            raise _SimulatedCrash('Interrupted after call binding, before atomic call publication')
        return real_publish(source, destination)

    monkeypatch.setattr(instance_archive, '_publish', crash_before_call_publication)
    run_args = [
        'run', '--experiment-dir', 'experiments/unpublished', '--script', 'code/unpublished.py',
        '--declare', 'unpublished1', '--question', 'Probe pre-publication interruption',
        '--criterion', 'Preserve the original admission result',
    ]
    raw = bridge._encoded(dict(submission_ref='S001', arguments=run_args))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server0, raw)
    monkeypatch.setattr(instance_archive, '_publish', real_publish)
    assert len(publication_attempts) == 1
    call_id = publication_attempts[0]
    assert bound_before_publication[0]['call_id'] == call_id
    assert bound_before_publication[0]['state'] == 'dispatched'
    assert not (Path(config0['record_dir']) / 'calls' / call_id).exists()
    monkeypatch.setattr(
        local_experiments.LocalExecution, 'prepare',
        lambda *args, **kwargs: pytest.fail('Recovery must not prepare another Local call'),
    )

    # Observation can prove non-acceptance without completing the original.
    unsealed = ledger.get(1, 'S001')
    before_observation = _fork_ledger_file_state(root)
    code, result, _, _ = bridge._resolve_submission_internal(
        ledger, unsealed, config=config0, work=work, attempt=0,
        config_sha256=submission_ledger.canonical_sha256(config0), read_only=True,
    )
    assert code == 2 and result['status'] == 'known_not_started'
    assert result['accepted'] is False
    assert _fork_ledger_file_state(root) == before_observation
    assert ledger.get(1, 'S001') == unsealed

    # A lookup already present at bridge startup is also observation only.
    _, retained_lookup = _send(server0, 'S005', ['lookup', '--call-id', call_id], retained=True)
    assert retained_lookup['result']['status'] == 'unknown'
    assert ledger.get(1, 'S001') == unsealed
    before_fork_query = _fork_ledger_file_state(root)
    assert ledger.unresolved_fork_runs({1}) == [(1, call_id)]
    assert _fork_ledger_file_state(root) == before_fork_query

    lookup_raw = bridge._encoded(dict(submission_ref='S002', arguments=['lookup', '--call-id', call_id]))
    first_raw = raw if first_recovery == 'retry-first' else lookup_raw
    bridge._handle(server0, first_raw)
    first = c.read(server0.directory / 'response.json')
    original = ledger.get(1, 'S001')
    assert original['state'] == 'completed'
    assert original['response_code'] == 2
    assert original['response']['status'] == 'known_not_started'
    assert original['response']['accepted'] is False
    assert original['result_ref'] == bridge._bound_call_ref(original)
    before_fork_query = _fork_ledger_file_state(root)
    assert ledger.unresolved_fork_runs({1}) == []
    assert _fork_ledger_file_state(root) == before_fork_query

    # Replay both original run and lookup, keeping the first original receipt.
    bridge._handle(server0, raw)
    retry = c.read(server0.directory / 'response.json')
    bridge._handle(server0, lookup_raw)
    lookup = c.read(server0.directory / 'response.json')
    _, resumed = _send(server0, 'S003', ['resume', '--submission-ref', 'S001'])
    assert ledger.get(1, 'S001') == original
    lookup_receipt = ledger.get(1, 'S002')
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    server1 = _make_bridge_server(root, 1, 1, config_path, config1, launch=forbid_launch)
    bridge._handle(server1, raw)
    continued_run = c.read(server1.directory / 'response.json')
    bridge._handle(server1, lookup_raw)
    continued_lookup = c.read(server1.directory / 'response.json')
    _, continued = _send(server1, 'S004', ['resume', '--submission-ref', 'S001'])
    for reply in (first, retry, lookup, resumed, continued_run, continued_lookup, continued):
        assert reply['code'] == 2
        assert reply['result']['status'] == 'known_not_started'
        assert reply['result']['accepted'] is False
        assert reply['result']['call_id'] == call_id
        assert reply['result']['handoff']['action'] == 'reconcile_or_stop'
        assert reply['result']['handoff']['reason'] == 'execution_not_accepted'
    assert ledger.get(1, 'S001')['call_id'] == call_id
    assert ledger.get(1, 'S001') == original
    assert ledger.get(1, 'S002') == lookup_receipt
    assert ledger.unresolved_fork_runs({1}) == []
    assert e.Records(config1).calls() == []
    assert publication_attempts == [call_id]


@pytest.mark.parametrize('window', ['published-before-submit', 'popen-before-process-receipt'])
def test_fw6_local_published_startup_windows_preserve_accepted_original_without_replay(
    tmp_path, monkeypatch, execution_registry, fixed_code, window
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job)
    launches = []
    popen_calls = []
    submissions = []
    recovering = [False]
    real_popen = subprocess.Popen

    def tracked_launch(cfg, accepted, command, cwd):
        assert not recovering[0], 'Accepted startup recovery must not relaunch'
        launches.append(accepted['call_id'])
        return command, cwd, None

    server = _make_bridge_server(root, 1, 0, config_path, config, launch=tracked_launch)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    script = work / 'code/startup-window.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise RuntimeError("fake process only")\n', encoding='utf-8')

    def stop_before_submit(self, descriptor):
        submissions.append(descriptor.name)
        assert self.records.directory(descriptor.name).joinpath('accepted.json').is_file()
        raise _SimulatedCrash('Call was published before submit began')

    def fake_popen(*args, **kwargs):
        # subprocess is shared with the Git code-capture helper. Only replace
        # the scientific launch after its real bridge launcher was entered.
        if not launches:
            return real_popen(*args, **kwargs)
        assert not popen_calls, 'Only the original scientific process may start'
        popen_calls.append(args[0])
        return SimpleNamespace(
            pid=987654321, returncode=0, stdout=io.BytesIO(), stderr=io.BytesIO(),
            poll=lambda: 0, wait=lambda timeout: 0,
        )

    def stop_before_process_receipt(pid, task_ref, *, session_child):
        assert session_child
        assert pid == 987654321
        raise _SimulatedCrash('Popen returned before process.json could be published')

    if window == 'published-before-submit':
        monkeypatch.setattr(local_experiments.LocalExecution, 'submit', stop_before_submit)
    else:
        monkeypatch.setattr(local_experiments.subprocess, 'Popen', fake_popen)
        monkeypatch.setattr(runtime, 'process_identity', stop_before_process_receipt)
    args = [
        'run', '--experiment-dir', 'experiments/startup', '--script', 'code/startup-window.py',
        '--declare', 'startup1', '--question', 'Probe the original startup boundary',
        '--criterion', 'Reconcile the original accepted call',
    ]
    raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw)
    row = ledger.get(1, 'S001')
    call_id = row['call_id']
    assert isinstance(call_id, str)
    directory = Path(config['record_dir']) / 'calls' / call_id
    assert directory.joinpath('accepted.json').is_file()
    assert not directory.joinpath('process.json').exists()
    assert not directory.joinpath('terminal.json').exists()
    assert len(popen_calls) == (window == 'popen-before-process-receipt')
    assert submissions == ([call_id] if window == 'published-before-submit' else [])
    launches_before = list(launches)
    recovering[0] = True
    monkeypatch.setattr(
        local_experiments.LocalExecution, 'submit',
        lambda *args, **kwargs: pytest.fail('Accepted startup recovery must not resubmit'),
    )
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, lookup = _send(server, 'S002', ['lookup', '--call-id', call_id])
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    for reply in (retry, lookup, resumed):
        assert reply['code'] == 2
        assert reply['result']['status'] == 'unknown'
        assert reply['result']['accepted'] is True
        assert reply['result']['call_id'] == call_id
        assert reply['result']['handoff']['action'] == 'reconcile_or_stop'
    assert ledger.get(1, 'S001')['call_id'] == call_id
    assert ledger.get(1, 'S001')['state'] != 'completed'
    assert ledger.get(1, 'S001')['result_ref']['kind'] == 'calls'
    assert ledger.get(1, 'S001')['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')
    assert launches == launches_before


@pytest.mark.parametrize('first_observation', ['response', 'recovery'])
@pytest.mark.parametrize('damage', ['missing', 'invalid',
    pytest.param('late-completion', marks=pytest.mark.process_e2e)])
def test_fw6_accepted_local_proof_survives_startup_uncertainty(
    tmp_path, monkeypatch, execution_registry, fixed_code, first_observation, damage
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    script = work / 'code/startup.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("original Local call")\n', encoding='utf-8')
    original_submit = local_experiments.LocalExecution.submit
    dispatched = []

    def interrupt_submit(executor, descriptor):
        dispatched.append((executor, descriptor, bridge._LOCAL_LAUNCH.get()))
        assert (executor.records.directory(descriptor.name) / 'accepted.json').is_file()
        if first_observation == 'recovery':
            raise _SimulatedCrash('Published before process startup acknowledgement')
        raise OSError('Published before process startup acknowledgement')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    arguments = ['run', '--experiment-dir', 'experiments/startup', '--script', 'code/startup.py',
        '--declare', 'startup', '--question', 'Observe startup acknowledgement',
        '--criterion', 'Preserve accepted original identity']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=arguments))
    if first_observation == 'recovery':
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw)
        unsealed = ledger.get(1, 'S001')
        _, observed, _, _ = bridge._resolve_submission_internal(
            ledger, unsealed, config=config, work=work, attempt=0,
            config_sha256=submission_ledger.canonical_sha256(config), read_only=True)
        assert observed['accepted'] is True
        assert ledger.get(1, 'S001') == unsealed
    bridge._handle(server, raw)
    first = c.read(server.directory / 'response.json')
    original = ledger.get(1, 'S001')
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    assert first['result']['status'] == 'unknown'
    assert first['result']['accepted'] is True
    assert original['result_ref']['kind'] == 'calls'
    assert original['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')
    assert len(dispatched) == 1

    if damage == 'missing':
        directory.rename(tmp_path / 'saved-accepted-call')
    elif damage == 'invalid':
        (directory / 'accepted.json').chmod(0o600)
        (directory / 'accepted.json').write_text('{}', encoding='utf-8')
    else:
        executor, descriptor, launch = dispatched[0]
        token = bridge._LOCAL_LAUNCH.set(launch)
        try:
            original_submit(executor, descriptor)
        finally:
            bridge._LOCAL_LAUNCH.reset(token)
        assert c.read(directory / 'completed.json')['status'] == 'known_success'
    monkeypatch.setattr(local_experiments.LocalExecution, 'submit',
        lambda *args, **kwargs: pytest.fail('Recovery must not resubmit an accepted Local call'))
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, resumed = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    for reply in (retry, resumed):
        assert reply['code'] == (2 if damage == 'late-completion' else 3)
        assert reply['result']['status'] == ('unknown' if damage == 'late-completion' else 'integrity_error')
        if damage == 'late-completion':
            assert reply['result']['accepted'] is True
    assert ledger.get(1, 'S001') == original
    if damage == 'late-completion':
        _, fresh = _send(server, 'S003', ['lookup', '--call-id', call_id])
        assert fresh['code'] == 0
        assert fresh['result']['call_id'] == call_id
        assert fresh['result']['state'] == 'succeeded'
        assert ledger.get(1, 'S001') == original
    assert len(dispatched) == 1


@pytest.mark.process_e2e
def test_fw6_first_fresh_lookup_observes_completed_unsealed_local_original(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    script = work / 'code/late-startup.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("completed original Local call")\n', encoding='utf-8')
    original_submit = local_experiments.LocalExecution.submit
    dispatched = []

    def interrupt_submit(executor, descriptor):
        dispatched.append((executor, descriptor, bridge._LOCAL_LAUNCH.get()))
        raise _SimulatedCrash('Published call before its first original response')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    raw = bridge._encoded(dict(submission_ref='S001', arguments=[
        'run', '--experiment-dir', 'experiments/late-startup', '--script', 'code/late-startup.py',
        '--declare', 'late', '--question', 'Observe the exact completed original',
        '--criterion', 'Fresh lookup observes terminal evidence without resubmission']))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw)
    unsealed = ledger.get(1, 'S001')
    assert unsealed['result_ref'] is None and unsealed['response'] is None
    call_id = unsealed['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    executor, descriptor, launch = dispatched[0]
    token = bridge._LOCAL_LAUNCH.set(launch)
    try:
        original_submit(executor, descriptor)
    finally:
        bridge._LOCAL_LAUNCH.reset(token)
    assert c.read(directory / 'completed.json')['status'] == 'known_success'
    monkeypatch.setattr(local_experiments.LocalExecution, 'submit',
        lambda *args, **kwargs: pytest.fail('Fresh lookup must not resubmit the original'))

    _, fresh = _send(server, 'S002', ['lookup', '--call-id', call_id])
    assert fresh['code'] == 0 and fresh['result']['call_id'] == call_id
    assert fresh['result']['state'] == 'succeeded'
    original = ledger.get(1, 'S001')
    assert original['result_ref']['kind'] == 'calls'
    assert original['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')
    assert original['result_ref']['calls'][0]['completed'] == e.proof(directory / 'completed.json')
    assert len(dispatched) == 1


@pytest.mark.parametrize('first_recovery', ['retry', 'resume'])
@pytest.mark.parametrize('late_evidence', ['process', 'completed'])
@pytest.mark.parametrize('previous_ref', ['unsealed', 'bound_call'])
def test_fw6_first_recovery_retains_late_local_acceptance(
    tmp_path, monkeypatch, execution_registry, fixed_code,
    first_recovery, late_evidence, previous_ref,
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    script = work / 'code/late-recovery.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("original call only")\n', encoding='utf-8')
    dispatches = []

    def interrupt_submit(executor, descriptor):
        dispatches.append(descriptor.name)
        raise _SimulatedCrash('Accepted before the first response was sealed')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    raw = bridge._encoded(dict(submission_ref='S001', arguments=[
        'run', '--experiment-dir', 'experiments/late-recovery', '--script', 'code/late-recovery.py',
        '--declare', 'late', '--question', 'Recover original acceptance',
        '--criterion', 'Preserve the exact original without dispatch']))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw)
    row = ledger.get(1, 'S001')
    assert row['response'] is None and row['result_ref'] is None
    call_id = row['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    retained_diagnostics = dict(public_error=dict(code='OriginalFault', diagnostic='Original cause'),
        diagnostic=dict(reference='D-original', path='diagnostics/original.json'),
        related_diagnostics=[dict(reference='D-related', path='diagnostics/related.json')])
    if previous_ref == 'bound_call':
        ledger.record_response(1, 'S001', state='unknown', response_code=2,
            response_json=dict(bridge._unknown()['result'], call_id=call_id, **retained_diagnostics),
            result_ref=bridge._bound_call_ref(row))
    # Model the original launcher publishing its receipts after the bridge died.
    # These exact identity bindings are sufficient for cached-proof verification;
    # a fresh provider observation is deliberately outside retry/resume.
    c.write(directory / 'process.json', dict(task_ref=dict(path=str(directory / 'accepted.json')),
        pid=987654321, start_ticks=123, pgid=987654321, sid=987654321))
    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id=call_id,
        scope=config['scope'], mechanism_binding=accepted['mechanism_binding']))
    if late_evidence == 'completed':
        c.write(directory / 'completed.json', dict(call_id=call_id, scope=config['scope'],
            mechanism_binding=accepted['mechanism_binding'], status='known_success', outputs=[], proofs=[]))
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovery must not redispatch'))
    seals = []
    real_record_response = server.ledger.record_response

    def track_seal(step, reference, **kwargs):
        if reference == 'S001':
            seals.append(kwargs)
        return real_record_response(step, reference, **kwargs)

    monkeypatch.setattr(server.ledger, 'record_response', track_seal)
    if first_recovery == 'retry':
        bridge._handle(server, raw)
        first = c.read(server.directory / 'response.json')
    else:
        _, first = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    original = ledger.get(1, 'S001')
    assert len(seals) == 1
    assert original['state'] == 'unknown'
    assert original['result_ref']['kind'] == 'calls'
    proof = original['result_ref']['calls'][0]
    assert proof['accepted'] == e.proof(directory / 'accepted.json')
    assert proof['completed'] == (e.proof(directory / 'completed.json') if late_evidence == 'completed' else None)
    assert first['code'] == 2 and first['result']['status'] == 'unknown'
    assert first['result']['accepted'] is True and first['result']['call_id'] == call_id
    if previous_ref == 'bound_call':
        assert {key: first['result'][key] for key in retained_diagnostics} == retained_diagnostics
        assert {key: original['response'][key] for key in retained_diagnostics} == retained_diagnostics
    assert 'no sealed original response' not in first['result']['note']
    if first_recovery == 'resume':
        assert first['result']['recovery'] == dict(submission_ref='S001', attempt=0,
            current_attempt_match=True, original_call_bound=True,
            same_turn_wait=experiment_client.supports_same_turn_wait(config['execution_interface']))
        assert first['result']['handoff']['action'] == 'poll_original'
        _, replay = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
        assert replay == first
    else:
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json') == first
    assert ledger.get(1, 'S001') == original
    assert len(seals) == 1 and dispatches == [call_id]


@pytest.mark.parametrize('fault_window,damage', [
    ('after_accept', 'invalid_json'),
    ('after_accept', 'call'),
    ('after_accept', 'attempt'),
    ('after_observation', 'scalar_json'),
    ('after_observation', 'interface'),
    ('after_observation', 'attempt'),
    ('after_positive_observation', 'invalid_json'),
    ('after_positive_observation', 'scope'),
    ('after_positive_observation', 'attempt'),
])
def test_fw6_acceptance_promotion_rejects_damaged_original(
    tmp_path, monkeypatch, execution_registry, fixed_code, fault_window, damage,
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    script = work / 'code/damaged-acceptance.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    dispatches = []

    def damage_receipt(call_id):
        path = Path(config['record_dir']) / 'calls' / call_id / 'accepted.json'
        accepted = c.read(path)
        if damage in {'invalid_json', 'scalar_json'}:
            replacement = path.with_name('damaged-accepted.json')
            replacement.write_text('{' if damage == 'invalid_json' else 'null\n', encoding='utf-8')
            replacement.replace(path)
        else:
            if damage == 'call':
                accepted['call_id'] = 'different-original'
            elif damage == 'scope':
                accepted['scope'] = dict(accepted['scope'], step=2)
            elif damage == 'attempt':
                accepted['native_attempt'] = dict(accepted['native_attempt'], number=1)
            else:
                accepted['interface'] = dict(accepted['interface'], executor='different:executor')
            c.write(path, accepted)

    def interrupt_submit(executor, descriptor):
        dispatches.append(descriptor.name)
        if fault_window == 'after_accept':
            damage_receipt(descriptor.name)
            raise OSError('Accepted original damaged before response acquisition')
        raise _SimulatedCrash('Accepted before its original response')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    raw = bridge._encoded(dict(submission_ref='S001', arguments=[
        'run', '--experiment-dir', 'experiments/damaged-acceptance', '--script', 'code/damaged-acceptance.py',
        '--declare', 'damaged', '--question', 'Verify the exact accepted original',
        '--criterion', 'Never promote damaged or mismatched acceptance']))
    real_bound_call_outcome = e.bound_call_outcome
    if fault_window in {'after_observation', 'after_positive_observation'}:
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw)
        call_id = dispatches[0]
        directory = Path(config['record_dir']) / 'calls' / call_id
        # A late original process receipt makes the observer fall through to
        # normal call lookup. Damage its accepted identity before proof sealing.
        if fault_window == 'after_observation':
            c.write(directory / 'process.json', dict(task_ref=dict(path=str(directory / 'accepted.json')),
                pid=987654321, start_ticks=123, pgid=987654321, sid=987654321))

        def damage_after_observation(*args, **kwargs):
            result = real_bound_call_outcome(*args, **kwargs)
            if fault_window == 'after_positive_observation':
                assert result['accepted'] is True
            else:
                assert result is None
            damage_receipt(call_id)
            return result

        monkeypatch.setattr(e, 'bound_call_outcome', damage_after_observation)
    bridge._handle(server, raw)
    first = c.read(server.directory / 'response.json')
    assert first['code'] == 3 and first['result']['status'] == 'integrity_error'
    assert first['result'].get('accepted') is not True
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    original = ledger.get(1, 'S001')
    assert original['result_ref'] is None and original['response'] is None
    monkeypatch.setattr(e, 'bound_call_outcome', real_bound_call_outcome)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Damaged original must not be resubmitted'))
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    assert retry['result'].get('accepted') is not True
    assert retry['result']['status'] != 'known_not_started'
    _, resumed = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resumed['result'].get('accepted') is not True
    assert resumed['result']['status'] != 'known_not_started'
    assert not bridge._has_accepted_call_evidence(ledger.get(1, 'S001'))
    assert dispatches == [original['call_id']]


@pytest.mark.parametrize('lock_name', ['node', 'accept'])
@pytest.mark.parametrize(('first_observation', 'response_acceptance'), [
    ('response', True), ('response', False), ('retry', None), ('resume', None),
])
def test_fw6_post_accept_failure_keeps_proof_during_real_lock_contention(
    tmp_path, monkeypatch, execution_registry, fixed_code, lock_name, response_acceptance,
    first_observation,
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    script = work / 'code/locked-startup.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("startup never acknowledged")\n', encoding='utf-8')

    def fail_after_accept(executor, descriptor):
        if first_observation != 'response':
            raise _SimulatedCrash('Accepted call before its first response')
        raise OSError('Accepted call failed before process receipt')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', fail_after_accept)
    real_execute = bridge._execute
    real_bound_call_outcome = e.bound_call_outcome
    held = []

    def execute_then_hold_lock(*args, **kwargs):
        response = real_execute(*args, **kwargs)
        assert response['result']['accepted'] is True
        if not response_acceptance:
            response['result'].pop('accepted')
        path = (Path(config['record_dir']) / 'node.lock' if lock_name == 'node' else
            Path(config['admission']['directory']) / 'accept.lock')
        fd = os.open(path, os.O_RDONLY)
        held.append(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        contended = real_bound_call_outcome(config, response['result']['call_id'], read_only=True)
        assert contended['status'] == 'unknown' and contended.get('accepted') is not True
        return response

    arguments = [
        'run', '--experiment-dir', 'experiments/locked-startup', '--script', 'code/locked-startup.py',
        '--declare', 'locked', '--question', 'Preserve accepted proof under contention',
        '--criterion', 'No acceptance downgrade']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=arguments))
    if first_observation == 'response':
        monkeypatch.setattr(bridge, '_execute', execute_then_hold_lock)
        monkeypatch.setattr(e, 'bound_call_outcome',
            lambda *args, **kwargs: pytest.fail('Published acceptance must not enter binding-only recovery'))
    else:
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw)
        path = (Path(config['record_dir']) / 'node.lock' if lock_name == 'node' else
            Path(config['admission']['directory']) / 'accept.lock')
        held.append(os.open(path, os.O_RDONLY))
        fcntl.flock(held[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovery must not redispatch'))
    try:
        if first_observation == 'resume':
            _, first = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
        else:
            bridge._handle(server, raw)
            first = c.read(server.directory / 'response.json')
    finally:
        for fd in held:
            os.close(fd)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    original = ledger.get(1, 'S001')
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    assert first['result']['status'] == 'unknown'
    assert first['result']['accepted'] is True
    assert original['result_ref']['kind'] == 'calls'
    assert original['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')
    directory.rename(tmp_path / 'saved-locked-call')
    bridge._handle(server, raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'
    assert ledger.get(1, 'S001') == original


@pytest.mark.parametrize('executor', ['local_execution:command', 'remote_execution:fixture'])
def test_fw6_readonly_late_acceptance_returns_verified_binding_without_writes(
    tmp_path, monkeypatch, remote_registry, fixed_code, executor,
):
    root = _prepare_instance(tmp_path, execution_config=dict(
        executor=executor, configuration=dict(max_seconds=60,
            **(dict(run_argv=[sys.executable]) if executor == 'local_execution:command' else {}))))
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []),
        executor=executor)
    server = _make_bridge_server(root, 1, 0, config_path, config)

    def interrupt_submit(execution_adapter, descriptor):
        raise _SimulatedCrash('Accepted original before response acquisition')

    adapter = local_experiments.LocalExecution if executor == 'local_execution:command' else DifferentExternalIdentity
    monkeypatch.setattr(adapter, 'submit', interrupt_submit)
    source = work / ('code/readonly.py' if executor == 'local_execution:command' else 'code/payload.json')
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text('print("original")\n' if executor == 'local_execution:command' else
        '{"message":"remote-original"}', encoding='utf-8')
    payload_args = (['--experiment-dir', 'experiments/readonly', '--script', 'code/readonly.py']
        if executor == 'local_execution:command' else ['--payload', 'code/payload.json', '--new-plan'])
    with pytest.raises(_SimulatedCrash):
        _send(server, 'S001', ['run', *payload_args, '--declare', 'readonly',
            '--question', 'Observe late acceptance', '--criterion', 'Keep exact original binding'])
    ledger = server.ledger
    original = ledger.get(1, 'S001')
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id=call_id,
        scope=config['scope'], mechanism_binding=accepted['mechanism_binding']))
    if executor == 'local_execution:command':
        c.write(directory / 'process.json', dict(task_ref=dict(path=str(directory / 'accepted.json')),
            pid=987654321, start_ticks=123, pgid=987654321, sid=987654321))
    # A retained alias must consume late acceptance while preserving both rows.
    ledger.reserve(1, 'S002', attempt=0, command='lookup',
        request_bytes=bridge._encoded(dict(submission_ref='S002', arguments=['lookup', '--call-id', call_id])),
        config_sha256=submission_ledger.canonical_sha256(config))
    ledger.bind_call(1, 'S002', call_id)
    ledger.record_response(1, 'S002', state='unknown', response_code=2,
        response_json=dict(bridge._unknown()['result'], call_id=call_id),
        result_ref=bridge._bound_call_ref(original))
    alias = ledger.get(1, 'S002')
    before = _fork_ledger_file_state(root)
    code, result, _, meta = bridge._resolve_submission_internal(
        ledger, alias, config=config, work=work, attempt=0,
        config_sha256=submission_ledger.canonical_sha256(config), read_only=True, for_resume=True)
    assert code == 2 and result['status'] == 'unknown'
    assert result['accepted'] is True and result['call_id'] == call_id
    assert meta['external_bindings'] == {call_id: call_id}
    assert result['recovery']['original_call_bound'] is True
    assert ledger.get(1, 'S001') == original and ledger.get(1, 'S002') == alias
    assert _fork_ledger_file_state(root) == before
    # The first writable recovery must also preserve published nonLocal acceptance.
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovery must not redispatch'))
    _, recovered = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    assert recovered['result']['accepted'] is True
    sealed = ledger.get(1, 'S001')
    assert sealed['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')


@pytest.mark.parametrize('response_status', ['caller_error', 'known_not_started', 'integrity_error'])
def test_fw6_postpublication_error_seals_exact_original_integrity_receipt(
    tmp_path, monkeypatch, execution_registry, fixed_code, response_status,
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config)
    source = work / 'code/contradictory.py'
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    dispatches = []

    def fail_after_accept(execution_adapter, descriptor):
        dispatches.append(descriptor.name)
        raise OSError('Accepted original before startup acknowledgement')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', fail_after_accept)
    execute = bridge._execute

    def contradict_response(*args, **kwargs):
        response = execute(*args, **kwargs)
        assert response['result']['accepted'] is True
        response['code'] = 3 if response_status == 'integrity_error' else 2
        response['result']['status'] = response_status
        response['result']['accepted'] = False
        if response_status == 'integrity_error':
            response['result'].pop('call_id')
        return response

    monkeypatch.setattr(bridge, '_execute', contradict_response)
    raw, first = _send(server, 'S001', ['run', '--experiment-dir', 'experiments/contradictory',
        '--script', 'code/contradictory.py', '--declare', 'contradictory',
        '--question', 'Preserve acceptance despite conflicting response',
        '--criterion', 'Keep durable exact original failure'])
    ledger = server.ledger
    original = ledger.get(1, 'S001')
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    assert first['code'] == 3 and first['result']['status'] == 'integrity_error'
    assert first['result']['call_id'] == call_id and first['result']['accepted'] is True
    assert original['state'] == 'integrity_error' and original['response_code'] == 3
    assert original['response']['call_id'] == call_id
    assert original['result_ref']['kind'] == 'calls'
    assert original['result_ref']['calls'][0]['call_id'] == call_id
    assert original['result_ref']['calls'][0]['accepted'] == e.proof(directory / 'accepted.json')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Integrity receipt must never redispatch'))
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, resumed = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    for reply in (retry, resumed):
        assert reply['code'] == 3 and reply['result']['status'] == 'integrity_error'
        assert reply['result']['call_id'] == call_id
        assert reply['result']['diagnostic'] == first['result']['diagnostic']
    directory.rename(tmp_path / 'saved-contradictory-call')
    bridge._handle(server, raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'
    assert ledger.get(1, 'S001') == original and dispatches == [call_id]


@pytest.mark.parametrize('address', ['exact', 'short', 'unicode_short', 'different'])
def test_fw6_bound_call_alias_resume_retains_exact_origin_attempt(
    tmp_path, monkeypatch, execution_registry, fixed_code, address,
):
    root = _prepare_instance(tmp_path, resume_policy=dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True))
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job)
    server0 = _make_bridge_server(root, 1, 0, config_path, config0)
    ledger = submission_ledger.SubmissionLedger(server0.ledger_path)
    script = work / 'code/alias-origin.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("original attempt")\n', encoding='utf-8')

    def interrupt_submit(executor, descriptor):
        raise _SimulatedCrash('Original accepted before response seal')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    arguments = ['run', '--experiment-dir', 'experiments/alias-origin', '--script', 'code/alias-origin.py',
        '--declare', 'alias', '--question', 'Retain exact attempt identity',
        '--criterion', 'No current authority from a later alias']
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server0, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    target = ledger.get(1, 'S001')
    call_id = target['call_id']
    directory = Path(config0['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id=call_id,
        scope=config0['scope'], mechanism_binding=accepted['mechanism_binding']))
    # Freeze the original acceptance, then retain a binding-only lookup receipt
    # from a later native attempt, as produced by the old uncertainty path.
    bridge._resolve_submission_internal(ledger, target, config=config0, work=work, attempt=0,
        config_sha256=submission_ledger.canonical_sha256(config0))
    original = ledger.get(1, 'S001')
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    server1 = _make_bridge_server(root, 1, 1, config_path, config1)
    requested_call = {'exact': call_id, 'short': 'C1', 'unicode_short': 'C１', 'different': 'different-call'}[address]
    if address != 'different':
        assert e.resolve_call_id(e.Records(config1), requested_call) == call_id
    ledger.reserve(1, 'S002', attempt=1, command='lookup',
        request_bytes=bridge._encoded(dict(submission_ref='S002', arguments=['lookup', '--call-id', requested_call])),
        config_sha256=submission_ledger.canonical_sha256(config1))
    ledger.bind_call(1, 'S002', call_id)
    ledger.record_response(1, 'S002', state='unknown', response_code=2,
        response_json=dict(bridge._unknown()['result'], call_id=call_id),
        result_ref=bridge._bound_call_ref(original))
    alias = ledger.get(1, 'S002')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Alias recovery must not redispatch'))
    _, resumed = _send(server1, 'S003', ['resume', '--submission-ref', 'S002'])
    if address == 'different':
        assert resumed['code'] == 3 and resumed['result']['status'] == 'integrity_error'
        assert ledger.get(1, 'S001') == original and ledger.get(1, 'S002') == alias
        return
    assert resumed['result']['accepted'] is True and resumed['result']['call_id'] == call_id
    assert resumed['result']['recovery'] == dict(submission_ref='S001', attempt=0,
        current_attempt_match=False, original_call_bound=True, same_turn_wait=False)
    assert resumed['result']['handoff']['action'] == 'reconcile_or_stop'
    assert resumed['result']['handoff']['reason'] == 'original_attempt_reconciliation_required'
    assert ledger.get(1, 'S003')['result_ref'] == dict(kind='resume', target_ref='S001', origin_attempt=0)
    _, replay = _send(server1, 'S003', ['resume', '--submission-ref', 'S002'])
    assert replay == resumed
    assert ledger.get(1, 'S001') == original and ledger.get(1, 'S002') == alias


@pytest.mark.parametrize('command,recovery', [
    ('query', 'retry'),
    ('cancel', 'retry'),
    ('query', 'resume'),
    ('lookup', 'resume'),
    ('collect', 'resume'),
    ('cancel', 'resume'),
    ('reconcile', 'resume'),
    ('retire', 'resume'),
    ('note', 'resume'),
])
def test_fw6_bound_call_alias_replay_preserves_readonly_original(
    tmp_path, monkeypatch, execution_registry, fixed_code, command, recovery,
):
    root = _prepare_instance(tmp_path)
    work, config, config_path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, config_path, config,
        launch=lambda *args: pytest.fail('An unpublished original must never launch'))
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    script = work / 'code/alias-readonly.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    real_publish = instance_archive._publish

    def crash_before_call_publication(source, destination):
        if Path(destination).parent == Path(config['record_dir']) / 'calls':
            raise _SimulatedCrash('Interrupted before atomic call publication')
        return real_publish(source, destination)

    monkeypatch.setattr(instance_archive, '_publish', crash_before_call_publication)
    with pytest.raises(_SimulatedCrash):
        _send(server, 'S001', ['run', '--experiment-dir', 'experiments/alias-readonly',
            '--script', 'code/alias-readonly.py', '--declare', 'alias-readonly',
            '--question', 'Keep cached observation read only', '--criterion', 'No original retirement'])
    monkeypatch.setattr(instance_archive, '_publish', real_publish)
    original = ledger.get(1, 'S001')
    call_id = original['call_id']
    assert not (Path(config['record_dir']) / 'calls' / call_id).exists()
    held = os.open(Path(config['record_dir']) / 'node.lock', os.O_RDONLY)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    alias_arguments = [command, '--call-id', call_id]
    if command == 'note':
        (work / 'alias-note.txt').write_text('Observe only the original call.\n', encoding='utf-8')
        alias_arguments.extend(['--note-id', 'alias-note', '--note-file', 'alias-note.txt'])
    try:
        raw, first = _send(server, 'S002', alias_arguments)
    finally:
        os.close(held)
    alias = ledger.get(1, 'S002')
    assert first['result']['status'] == 'unknown'
    assert alias['result_ref'] == bridge._bound_call_ref(original)
    assert ledger.get(1, 'S001') == original
    assert ledger.unresolved_fork_runs({1}) == [(1, call_id)]
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Cached observation must not redispatch'))
    if recovery == 'retry':
        bridge._handle(server, raw)
        replay = c.read(server.directory / 'response.json')
    else:
        _, replay = _send(server, 'S003', ['resume', '--submission-ref', 'S002'])
    assert replay['code'] == 2
    assert replay['result']['status'] == 'known_not_started'
    assert replay['result']['accepted'] is False
    assert replay['result']['call_id'] == call_id
    assert ledger.get(1, 'S001') == original
    assert ledger.get(1, 'S002') == alias
    assert ledger.unresolved_fork_runs({1}) == [(1, call_id)]
    # The sealed resume stores the canonical run identity, while its frozen
    # request still passes through the read-only alias. Replays and further
    # resumes must keep that path even after the node lock becomes available.
    if recovery == 'resume':
        saved_resume = ledger.get(1, 'S003')
        assert saved_resume['result_ref'] == dict(kind='resume', target_ref='S001', origin_attempt=0)
        for _ in range(2):
            _, repeated = _send(server, 'S003', ['resume', '--submission-ref', 'S002'])
            assert repeated == replay
            assert ledger.get(1, 'S001') == original
        _, nested = _send(server, 'S004', ['resume', '--submission-ref', 'S003'])
        _, nested_repeat = _send(server, 'S004', ['resume', '--submission-ref', 'S003'])
        assert nested_repeat == nested
        assert nested['result'] == replay['result']
        assert ledger.get(1, 'S001') == original
        assert ledger.get(1, 'S002') == alias
        assert ledger.get(1, 'S003') == saved_resume
        assert ledger.unresolved_fork_runs({1}) == [(1, call_id)]
        # A fresh direct resume still owns the run's existing recovery authority.
        _, direct = _send(server, 'S005', ['resume', '--submission-ref', 'S001'])
        assert direct['result']['status'] == 'known_not_started'
        assert ledger.get(1, 'S001')['state'] == 'completed'


@pytest.mark.parametrize('alias_attempt,command,saved_target', [
    (0, 'query', 'S001'),
    (1, 'query', 'S001'),
    (0, 'query', 'S002'),
    (1, 'query', 'S002'),
    (1, 'lookup', 'S002'),
    (1, 'collect', 'S002'),
    (1, 'cancel', 'S002'),
    (1, 'reconcile', 'S002'),
    (1, 'retire', 'S002'),
    (1, 'note', 'S002'),
])
def test_fw6_previously_sealed_alias_resume_verifies_direct_attempt(
    tmp_path, monkeypatch, execution_registry, fixed_code, alias_attempt, command, saved_target,
):
    root = _prepare_instance(tmp_path, resume_policy=dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True))
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job)
    server0 = _make_bridge_server(root, 1, 0, config_path, config0)
    ledger = submission_ledger.SubmissionLedger(server0.ledger_path)
    script = work / 'code/old-alias-origin.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("original attempt")\n', encoding='utf-8')

    def interrupt_submit(executor, descriptor):
        raise _SimulatedCrash('Original accepted before response seal')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', interrupt_submit)
    with pytest.raises(_SimulatedCrash):
        _send(server0, 'S001', ['run', '--experiment-dir', 'experiments/old-alias-origin',
            '--script', 'code/old-alias-origin.py', '--declare', 'old-alias',
            '--question', 'Retain exact old receipt provenance', '--criterion', 'No new attempt authority'])
    target = ledger.get(1, 'S001')
    call_id = target['call_id']
    directory = Path(config0['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id=call_id,
        scope=config0['scope'], mechanism_binding=accepted['mechanism_binding']))
    bridge._resolve_submission_internal(ledger, target, config=config0, work=work, attempt=0,
        config_sha256=submission_ledger.canonical_sha256(config0))
    original = ledger.get(1, 'S001')
    assert original['result_ref']['kind'] == 'calls'
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    server1 = _make_bridge_server(root, 1, 1, config_path, config1)
    alias_config = config1 if alias_attempt == 1 else config0
    alias_arguments = [command, '--call-id', call_id]
    if command == 'note':
        (work / 'alias-note.txt').write_text('Observe only the original call.\n', encoding='utf-8')
        alias_arguments.extend(['--note-id', 'alias-note', '--note-file', 'alias-note.txt'])
    ledger.reserve(1, 'S002', attempt=alias_attempt, command=command,
        request_bytes=bridge._encoded(dict(submission_ref='S002', arguments=alias_arguments)),
        config_sha256=submission_ledger.canonical_sha256(alias_config))
    ledger.bind_call(1, 'S002', call_id)
    ledger.record_response(1, 'S002', state='unknown', response_code=2,
        response_json=dict(bridge._unknown()['result'], call_id=call_id),
        result_ref=bridge._bound_call_ref(original))
    alias = ledger.get(1, 'S002')
    arguments = ['resume', '--submission-ref', 'S002']
    raw = bridge._encoded(dict(submission_ref='S003', arguments=arguments))
    ledger.reserve(1, 'S003', attempt=1, command='resume', request_bytes=raw,
        config_sha256=submission_ledger.canonical_sha256(config1))
    # The prior same-protocol implementation sealed the direct alias identity
    # in both the result reference and its public recovery envelope.
    old_result = dict(bridge._unknown()['result'], call_id=call_id, accepted=True,
        submission_ref='S002', recovery=dict(submission_ref='S002', attempt=1,
            current_attempt_match=True, original_call_bound=True,
            same_turn_wait=experiment_client.supports_same_turn_wait(config1['execution_interface'])),
        handoff=dict(action='poll_original', reason='same_attempt_original_bound', call_id=call_id,
            instruction='Query only this verified same-attempt original call; never resubmit.'))
    ledger.record_response(1, 'S003', state='completed', response_code=2,
        response_json=old_result, result_ref=dict(kind='resume', target_ref=saved_target, origin_attempt=1))
    sealed_resume = ledger.get(1, 'S003')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Sealed alias resume must not redispatch'))
    bridge._handle(server1, raw)
    replay = c.read(server1.directory / 'response.json')
    if alias_attempt == 1 and saved_target == 'S002':
        assert replay['code'] == 2
        assert replay['result']['accepted'] is True and replay['result']['call_id'] == call_id
        assert replay['result']['recovery'] == dict(submission_ref='S001', attempt=0,
            current_attempt_match=False, original_call_bound=True, same_turn_wait=False)
        assert replay['result']['handoff']['action'] == 'reconcile_or_stop'
        assert replay['result']['handoff']['reason'] == 'original_attempt_reconciliation_required'
        # Old producers also flattened nested resumes to the same direct alias.
        old_nested_raw = bridge._encoded(dict(submission_ref='S004',
            arguments=['resume', '--submission-ref', 'S003']))
        ledger.reserve(1, 'S004', attempt=1, command='resume', request_bytes=old_nested_raw,
            config_sha256=submission_ledger.canonical_sha256(config1))
        ledger.record_response(1, 'S004', state='completed', response_code=2,
            response_json=old_result, result_ref=dict(kind='resume', target_ref='S002', origin_attempt=1))
        old_nested_receipt = ledger.get(1, 'S004')
        bridge._handle(server1, old_nested_raw)
        assert c.read(server1.directory / 'response.json')['result'] == replay['result']
        assert ledger.get(1, 'S004') == old_nested_receipt
        # A new canonical receipt may wrap that older chain without granting
        # current-attempt authority or rewriting any historical acknowledgement.
        nested_raw, nested = _send(server1, 'S005', ['resume', '--submission-ref', 'S004'])
        assert nested['result'] == replay['result']
        nested_receipt = ledger.get(1, 'S005')
        assert nested_receipt['result_ref'] == dict(kind='resume', target_ref='S001', origin_attempt=0)
        bridge._handle(server1, nested_raw)
        assert c.read(server1.directory / 'response.json') == nested
        assert ledger.get(1, 'S005') == nested_receipt
        # Matching attempt numbers cannot authorize a saved shortcut to an
        # unrelated existing submission outside the frozen request chain.
        ledger.reserve(1, 'S006', attempt=1, command='capabilities',
            request_bytes=bridge._encoded(dict(submission_ref='S006', arguments=['capabilities'])),
            config_sha256=submission_ledger.canonical_sha256(config1))
        ledger.record_response(1, 'S006', state='completed', response_code=0,
            response_json=dict(status='capabilities'), result_ref=dict(kind='readonly'))
        unrelated = ledger.get(1, 'S006')
        wrong_raw = bridge._encoded(dict(submission_ref='S007', arguments=arguments))
        ledger.reserve(1, 'S007', attempt=1, command='resume', request_bytes=wrong_raw,
            config_sha256=submission_ledger.canonical_sha256(config1))
        ledger.record_response(1, 'S007', state='completed', response_code=0,
            response_json=dict(status='capabilities'),
            result_ref=dict(kind='resume', target_ref='S006', origin_attempt=1))
        bridge._handle(server1, wrong_raw)
        rejected = c.read(server1.directory / 'response.json')
        assert rejected['code'] == 3 and rejected['result']['status'] == 'integrity_error'
        assert ledger.get(1, 'S006') == unrelated
    else:
        # A numerically valid saved attempt that belongs to neither the alias
        # nor the original cannot use the old direct-alias compatibility path.
        assert replay['code'] == 3 and replay['result']['status'] == 'integrity_error'
    assert ledger.get(1, 'S001') == original
    assert ledger.get(1, 'S002') == alias
    assert ledger.get(1, 'S003') == sealed_resume


def test_fw6_unbound_known_not_started_receipt_survives_attempt_change(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path, resume_policy=dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True))
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job)
    script = work / 'code/unavailable.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')

    def unavailable(*args):
        raise e.UnsupportedExecution('Fixture launcher is unavailable')

    unavailable.check_available = unavailable
    server0 = _make_bridge_server(root, 1, 0, config_path, config0, launch=unavailable)
    arguments = ['run', '--experiment-dir', 'experiments/unavailable', '--script', 'code/unavailable.py',
        '--declare', 'unavailable', '--question', 'Observe refusal', '--criterion', 'No dispatch']
    raw, first = _send(server0, 'S001', arguments)
    ledger = submission_ledger.SubmissionLedger(server0.ledger_path)
    original = ledger.get(1, 'S001')
    assert first['result']['status'] == 'known_not_started'
    assert first['result']['accepted'] is False
    assert original['call_id'] is None
    assert original['result_ref'] == dict(kind='calls', calls=[])
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1)
    server1 = _make_bridge_server(root, 1, 1, config_path, config1, launch=unavailable)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Refusal recovery must not redispatch'))
    bridge._handle(server1, raw)
    retry = c.read(server1.directory / 'response.json')
    _, resumed = _send(server1, 'S002', ['resume', '--submission-ref', 'S001'])
    _, chained = _send(server1, 'S003', ['resume', '--submission-ref', 'S002'])
    for reply in (retry, resumed, chained):
        assert reply['code'] == 2
        assert reply['result']['status'] == 'known_not_started'
        assert reply['result']['accepted'] is False
        assert not reply['result'].get('call_id')
    assert ledger.get(1, 'S001') == original
    assert e.Records(config1).calls() == []


@pytest.mark.parametrize('obstacle', [
    'active-node-lock', 'active-accept-lock', 'missing-node-lock', 'missing-accept-lock',
    'published-missing-accepted', 'published-malformed-accepted',
])
def test_fw6_local_uncertain_or_damaged_publication_keeps_original_without_new_locks(
    tmp_path, monkeypatch, execution_registry, obstacle
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, _ = _bind_attempt(root, 1, job)
    records = Path(config['record_dir'])
    node_lock = records / 'node.lock'
    accept_lock = (
        Path(config['admission']['directory']) / 'accept.lock'
        if config.get('admission', {}).get('mode') == 'soft' else records / 'accept.lock'
    )
    for path in (node_lock, accept_lock):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    ledger.reserve(
        1, 'S001', attempt=0, command='run',
        request_bytes=bridge._encoded(dict(submission_ref='S001', arguments=['run', '--script', 'code/original.py'])),
        config_sha256=submission_ledger.canonical_sha256(config),
    )
    call_id = '0001-original-startup-unconfirmed'
    ledger.bind_call(1, 'S001', call_id)
    if obstacle.startswith('published-'):
        directory = records / 'calls' / call_id
        directory.mkdir(parents=True)
        if obstacle == 'published-malformed-accepted':
            (directory / 'accepted.json').write_text('{broken-json', encoding='utf-8')
    if obstacle == 'missing-node-lock':
        node_lock.unlink()
    elif obstacle == 'missing-accept-lock':
        accept_lock.unlink()
    held = None
    if obstacle.startswith('active-'):
        active = node_lock if obstacle == 'active-node-lock' else accept_lock
        held = os.open(active, os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    before_locks = {
        path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) if path.exists() else None
        for path in (node_lock, accept_lock)
    }
    row = ledger.get(1, 'S001')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Read-only observation must not execute'))
    def observe():
        return bridge._resolve_submission_internal(
            ledger, row, config=config, work=work, attempt=0,
            config_sha256=submission_ledger.canonical_sha256(config), read_only=True,
        )
    try:
        if obstacle == 'published-malformed-accepted':
            with pytest.raises(e.IntegrityError, match='acceptance receipt is unreadable'):
                observe()
        else:
            code, result, state, _ = observe()
            assert code == 2 and result['status'] == 'unknown'
            assert result.get('accepted') is not False
            assert result['call_id'] == call_id
            assert result['handoff']['action'] == 'reconcile_or_stop'
            assert state != 'completed'
    finally:
        if held is not None:
            os.close(held)
    assert ledger.get(1, 'S001') == row
    assert {
        path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) if path.exists() else None
        for path in (node_lock, accept_lock)
    } == before_locks


@pytest.mark.process_e2e
def test_fw6_fresh_lookup_under_lock_keeps_original_attempt_on_resume(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path, resume_policy=dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True))
    job = c.build_job(root, 1, 'W', [])
    work, config0, path0 = _bind_attempt(root, 1, job)
    server0 = _make_bridge_server(root, 1, 0, path0, config0)
    script = work / 'code/lookup-lock.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('print("completed original")\n', encoding='utf-8')
    with monkeypatch.context() as interrupted:
        def crash_before_seal(*args, **kwargs):
            raise _SimulatedCrash('Original completed before its response seal')
        interrupted.setattr(bridge._server_ledger(server0), 'record_response', crash_before_seal)
        with pytest.raises(_SimulatedCrash):
            _send(server0, 'S001', ['run', '--experiment-dir', 'experiments/lookup-lock',
                '--script', 'code/lookup-lock.py', '--declare', 'lookup-lock',
                '--question', 'Observe the original attempt', '--criterion', 'Keep its identity'])
    ledger = server0.ledger
    call_id = ledger.get(1, 'S001')['call_id']
    directory = Path(config0['record_dir']) / 'calls' / call_id
    assert c.read(directory / 'completed.json')['status'] == 'known_success'
    _, config1, path1 = _bind_attempt(root, 1, job, attempt=1)
    server1 = _make_bridge_server(root, 1, 1, path1, config1)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Lookup recovery must not redispatch'))
    with (Path(config0['record_dir']) / 'node.lock').open('rb') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _, lookup = _send(server1, 'S002', ['lookup', '--call-id', call_id])
    assert lookup['code'] == 2 and lookup['result']['status'] == 'unknown'
    alias = ledger.get(1, 'S002')
    raw, resumed = _send(server1, 'S003', ['resume', '--submission-ref', 'S002'])
    _, direct = _send(server1, 'S004', ['resume', '--submission-ref', 'S001'])
    for reply in (resumed, direct):
        assert reply['result']['call_id'] == call_id
        assert reply['result']['accepted'] is True
        assert reply['result']['recovery'] == dict(submission_ref='S001', attempt=0,
            current_attempt_match=False, original_call_bound=True, same_turn_wait=False)
        assert reply['result']['handoff']['action'] == 'reconcile_or_stop'
    bridge._handle(server1, raw)
    assert c.read(server1.directory / 'response.json') == resumed
    assert ledger.get(1, 'S002') == alias
    assert len(e.Records(config1).calls()) == 1


@pytest.mark.parametrize('producer_error', [e.IntegrityError, TimeoutError],
    ids=['integrity-failure', 'producer-timeout'])
def test_fw6_bad_process_after_acceptance_keeps_sticky_integrity_receipt(
    tmp_path, monkeypatch, execution_registry, fixed_code, producer_error
):
    root = _prepare_instance(tmp_path)
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, path, config)
    script = work / 'code/bad-process.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    dispatches = []

    def fail_after_accept(executor, descriptor):
        dispatches.append(descriptor.name)
        directory = Path(config['record_dir']) / 'calls' / descriptor.name
        assert (directory / 'accepted.json').is_file()
        c.write(directory / 'process.json', dict(task_ref=None))
        raise producer_error('Producer failed after call acceptance')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', fail_after_accept)
    raw, first = _send(server, 'S001', ['run', '--experiment-dir', 'experiments/bad-process',
        '--script', 'code/bad-process.py', '--declare', 'bad-process',
        '--question', 'Retain the accepted original failure', '--criterion', 'Keep exact status'])
    original = server.ledger.get(1, 'S001')
    call_id = original['call_id']
    assert first['code'] == 3 and first['result']['status'] == 'integrity_error'
    assert first['result']['call_id'] == call_id and first['result']['accepted'] is True
    assert original['state'] == 'integrity_error'
    assert original['response']['call_id'] == call_id
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted_bytes = (directory / 'accepted.json').read_bytes()
    (directory / 'process.json').unlink()
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Sticky integrity receipt must not execute'))
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    _, lookup = _send(server, 'S002', ['lookup', '--call-id', call_id])
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    for reply in (retry, lookup, resumed):
        assert reply['code'] == 3 and reply['result']['status'] == 'integrity_error'
        assert reply['result']['call_id'] == call_id
        assert reply['result']['diagnostic'] == first['result']['diagnostic']
    assert server.ledger.get(1, 'S001') == original
    assert (directory / 'accepted.json').read_bytes() == accepted_bytes
    assert dispatches == [call_id]
    directory.rename(tmp_path / 'lost-original-call')
    bridge._handle(server, raw)
    missing = c.read(server.directory / 'response.json')
    assert missing['code'] == 3 and missing['result']['status'] == 'integrity_error'
    assert server.ledger.get(1, 'S001') == original
    assert original['result_ref']['kind'] == 'calls'
    assert original['result_ref']['calls'][0]['call_id'] == call_id
    assert dispatches == [call_id]


def test_fw6_hard_crash_bad_process_recovery_seals_sticky_integrity_receipt(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path)
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, path, config)
    script = work / 'code/crashed-process.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    dispatches = []

    def crash_after_accept(executor, descriptor):
        dispatches.append(descriptor.name)
        directory = Path(config['record_dir']) / 'calls' / descriptor.name
        assert (directory / 'accepted.json').is_file()
        c.write(directory / 'process.json', dict(task_ref=None))
        raise _SimulatedCrash('Hard crash after invalid process publication')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', crash_after_accept)
    raw = bridge._encoded(dict(submission_ref='S001', arguments=[
        'run', '--experiment-dir', 'experiments/crashed-process',
        '--script', 'code/crashed-process.py', '--declare', 'crashed-process',
        '--question', 'Recover the accepted original after a hard crash',
        '--criterion', 'Seal the original integrity failure']))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw)
    ledger = server.ledger
    original = ledger.get(1, 'S001')
    assert original['state'] == 'dispatched' and original['response_json'] is None
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted_proof = e.proof(directory / 'accepted.json')
    call_files = [directory / name for name in ('accepted.json', 'process.json')]
    def call_file_state():
        return {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_size,
            path.stat().st_mtime_ns) for path in call_files}

    before_files = call_file_state()
    before_ledger = _fork_ledger_file_state(root)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Crash recovery must not redispatch'))

    code, inspected, _, _ = bridge._resolve_submission_internal(
        ledger, original, config=config, work=work, attempt=0,
        config_sha256=submission_ledger.canonical_sha256(config), read_only=True, for_resume=True)
    assert code == 3 and inspected['status'] == 'integrity_error'
    assert inspected['call_id'] == call_id and inspected['accepted'] is True
    assert ledger.get(1, 'S001') == original
    assert _fork_ledger_file_state(root) == before_ledger
    assert call_file_state() == before_files

    _, first = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert first['code'] == 3 and first['result']['status'] == 'integrity_error'
    assert first['result']['call_id'] == call_id and first['result']['accepted'] is True
    sealed = ledger.get(1, 'S001')
    assert sealed['state'] == 'integrity_error'
    assert sealed['result_ref']['kind'] == 'calls'
    assert sealed['result_ref']['calls'][0]['accepted'] == accepted_proof
    assert sealed['response']['note'] == first['result']['note']

    # Repairing the mutable process record cannot erase the sealed failure.
    (directory / 'process.json').unlink()
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    for reply in (resumed, retry):
        assert reply['code'] == 3 and reply['result']['status'] == 'integrity_error'
        assert reply['result']['call_id'] == call_id and reply['result']['accepted'] is True
        assert reply['result']['note'] == first['result']['note']
    assert ledger.get(1, 'S001') == sealed
    assert e.proof(directory / 'accepted.json') == accepted_proof
    assert dispatches == [call_id]


@pytest.mark.parametrize('damage_acceptance', [False, True], ids=['timeout-only', 'invalid-acceptance'])
def test_fw6_timeout_preserves_only_verified_acceptance(
    tmp_path, monkeypatch, execution_registry, fixed_code, damage_acceptance
):
    root = _prepare_instance(tmp_path)
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, path, config)
    script = work / 'code/producer-timeout.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('raise AssertionError("must never launch")\n', encoding='utf-8')
    dispatches = []

    def timeout_after_accept(executor, descriptor):
        dispatches.append(descriptor.name)
        accepted = Path(config['record_dir']) / 'calls' / descriptor.name / 'accepted.json'
        assert accepted.is_file()
        if damage_acceptance:
            broken = accepted.with_suffix('.broken')
            broken.write_text('{broken-json', encoding='utf-8')
            broken.replace(accepted)
        raise TimeoutError('Producer response was not received')

    monkeypatch.setattr(local_experiments.LocalExecution, 'submit', timeout_after_accept)
    raw, first = _send(server, 'S001', ['run', '--experiment-dir', 'experiments/producer-timeout',
        '--script', 'code/producer-timeout.py', '--declare', 'producer-timeout',
        '--question', 'Preserve original uncertainty', '--criterion', 'Verify acceptance before promotion'])
    original = server.ledger.get(1, 'S001')
    call_id = original['call_id']
    if damage_acceptance:
        assert first['code'] == 3 and first['result']['status'] == 'integrity_error'
        assert first['result'].get('accepted') is not True
        assert not bridge._has_accepted_call_evidence(original)
    else:
        assert first['code'] == 2 and first['result']['status'] == 'unknown'
        assert first['result']['call_id'] == call_id and first['result']['accepted'] is True
        assert original['state'] == 'unknown'
        assert bridge._has_accepted_call_evidence(original)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Timeout recovery must not redispatch'))
    bridge._handle(server, raw)
    retry = c.read(server.directory / 'response.json')
    assert retry['result']['status'] == first['result']['status']
    assert server.ledger.get(1, 'S001') == original
    assert dispatches == [call_id]


def test_fw6_legacy_nested_resume_chain_beyond_128_recovers_without_rewriting(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []))
    server = _make_bridge_server(root, 1, 0, path, config)
    _, first = _send(server, 'S001', ['capabilities'])
    assert first['code'] == 0
    ledger = server.ledger
    # The previous same-protocol producer flattened result_ref to S001 while
    # retaining each immediate target in the original request bytes.
    old_result = dict(first['result'], submission_ref='S001', recovery=dict(
        submission_ref='S001', attempt=0, current_attempt_match=True,
        original_call_bound=False, same_turn_wait=False))
    for index in range(2, 131):
        reference = f'S{index:03d}'
        raw = bridge._encoded(dict(submission_ref=reference,
            arguments=['resume', '--submission-ref', f'S{index - 1:03d}']))
        ledger.reserve(1, reference, attempt=0, command='resume', request_bytes=raw,
            config_sha256=submission_ledger.canonical_sha256(config))
        ledger.record_response(1, reference, state='completed', response_code=0,
            response_json=old_result, result_ref=dict(kind='resume', target_ref='S001', origin_attempt=0))
    originals_before = ledger.list_for_attempt(1, 0, read_only=True)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Historical resumes must not execute'))
    for index in (127, 128, 129, 130):
        _, reply = _send(server, f'S{index:03d}',
            ['resume', '--submission-ref', f'S{index - 1:03d}'])
        assert reply['code'] == 0
        assert reply['result'] == old_result
    assert ledger.list_for_attempt(1, 0, read_only=True) == originals_before
    raw, fresh = _send(server, 'S131', ['resume', '--submission-ref', 'S130'])
    assert fresh['code'] == 0 and fresh['result'] == old_result
    bridge._handle(server, raw)
    assert c.read(server.directory / 'response.json') == fresh
    assert ledger.get(1, 'S131')['result_ref'] == dict(kind='resume', target_ref='S001', origin_attempt=0)


@pytest.mark.parametrize('length,cross_attempt', [(16, False), (32, False), (64, False), (64, True)])
def test_fw6_terminal_caller_error_nested_resume_scan_is_linear(
    tmp_path, monkeypatch, execution_registry, length, cross_attempt
):
    root = _prepare_instance(tmp_path, resume_policy=dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True))
    job = c.build_job(root, 1, 'W', [])
    _, config, config_path = _bind_attempt(root, 1, job)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    _, first = _send(server, 'S001', ['capabilities'])
    ledger = server.ledger
    old_result = dict(first['result'], submission_ref='S001', recovery=dict(
        submission_ref='S001', attempt=0, current_attempt_match=True,
        original_call_bound=False, same_turn_wait=False))
    for index in range(2, length + 1):
        if cross_attempt and index == length // 2:
            _, config, config_path = _bind_attempt(root, 1, job, attempt=1)
            server = _make_bridge_server(root, 1, 1, config_path, config)
        reference = f'S{index:03d}'
        raw = bridge._encoded(dict(submission_ref=reference,
            arguments=['resume', '--submission-ref', f'S{index - 1:03d}']))
        ledger.reserve(1, reference, attempt=config['native_attempt']['number'], command='resume',
            request_bytes=raw, config_sha256=submission_ledger.canonical_sha256(config))
        ledger.record_response(1, reference, state='completed', response_code=0,
            response_json=old_result, result_ref=dict(kind='resume', target_ref='S001', origin_attempt=0))
    rejected_arguments = ['run', '--script', 'code/missing.py']
    _, rejected = _send(server, f'S{length + 1:03d}', rejected_arguments)
    assert rejected['result']['status'] == 'caller_error'
    originals = ledger.list_for_step(1, read_only=True)
    original_get = submission_ledger.SubmissionLedger.get
    original_configuration = bridge._submission_configuration
    lookups, configurations = [], []

    def observe_get(self, step, reference, *, read_only=True):
        assert read_only is True
        lookups.append(reference)
        return original_get(self, step, reference, read_only=read_only)

    def observe_configuration(config, row, **kwargs):
        configurations.append(row['submission_ref'])
        return original_configuration(config, row, **kwargs)

    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'get', observe_get)
    monkeypatch.setattr(bridge, '_submission_configuration', observe_configuration)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Closeout must not execute'))
    terminal = bridge.terminal_caller_error(root, job, server.record)
    assert terminal is not None and terminal['arguments'] == rejected_arguments
    assert len(configurations) <= length + 1
    assert len(lookups) <= (length // 2 if cross_attempt else 0)
    assert ledger.list_for_step(1, read_only=True) == originals

    # Even when its immediate parent was verified earlier in this scan, a new
    # hop must bind the canonical original, not an unrelated intermediate ref.
    with sqlite3.connect(str(ledger.path)) as connection:
        connection.execute('UPDATE submissions SET result_ref = ? WHERE step = 1 AND submission_ref = ?',
            (json.dumps(dict(kind='resume', target_ref='S002', origin_attempt=0)),
                f'S{length // 2 + 1:03d}'))
    with pytest.raises(e.IntegrityError, match='originating target binding'):
        bridge.terminal_caller_error(root, job, server.record)


def test_fw6_terminal_caller_error_loads_same_attempt_configuration_once(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    _, config, path = _bind_attempt(root, 1, job)
    server = _make_bridge_server(root, 1, 0, path, config)
    for index in range(1, 33):
        _, reply = _send(server, f'S{index:03d}', ['capabilities'])
        assert reply['code'] == 0
    arguments = ['run', '--script', 'code/missing.py']
    _, rejected = _send(server, 'S033', arguments)
    assert rejected['result']['status'] == 'caller_error'
    ledger = server.ledger
    original_rows = ledger.list_for_step(1, read_only=True)
    original_read = e.read
    configuration_reads = []

    def observe_read(path, *args, **kwargs):
        candidate = Path(path)
        if candidate.name == '000.json' and candidate.parent.name == 'interfaces':
            configuration_reads.append(candidate)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(e, 'read', observe_read)
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Closeout must not execute'))
    terminal = bridge.terminal_caller_error(root, job, server.record)
    assert terminal is not None and terminal['arguments'] == arguments
    assert 1 <= len(configuration_reads) <= 2
    assert ledger.list_for_step(1, read_only=True) == original_rows


def test_fw7_late_false_external_identity_is_rejected_before_polling(
    tmp_path, monkeypatch, remote_registry, fixed_code
):
    root = _prepare_instance(tmp_path, execution_config=dict(
        executor='remote_execution:fixture', configuration=dict(max_seconds=60)))
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []),
        executor='remote_execution:fixture', exec_config=dict(max_seconds=60))
    server = _make_bridge_server(root, 1, 0, path, config)
    payload = work / 'code/payload.json'
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text('{"message":"late original binding"}', encoding='utf-8')
    submissions = []

    def interrupt_submit(executor, descriptor):
        submissions.append(descriptor.name)
        raise _SimulatedCrash('Accepted before the external acknowledgement')

    monkeypatch.setattr(DifferentExternalIdentity, 'submit', interrupt_submit)
    with pytest.raises(_SimulatedCrash):
        _send(server, 'S001', ['run', '--payload', 'code/payload.json', '--new-plan',
            '--declare', 'late-external', '--question', 'Verify the late original receipt',
            '--criterion', 'Reject non-string external identities'])
    original = server.ledger.get(1, 'S001')
    call_id = original['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id=False,
        scope=config['scope'], mechanism_binding=accepted['mechanism_binding']))
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Invalid late binding must not execute'))
    monkeypatch.setattr(DifferentExternalIdentity, 'status_details',
        lambda *args, **kwargs: pytest.fail('Invalid external identity must not be polled'))
    monkeypatch.setattr(DifferentExternalIdentity, 'result',
        lambda *args, **kwargs: pytest.fail('Invalid external identity must not collect a result'))
    with pytest.raises(e.IntegrityError):
        e.Records(config).external(call_id)
    _, resumed = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resumed['code'] == 3 and resumed['result']['status'] == 'integrity_error'
    assert resumed['result'].get('recovery', {}).get('original_call_bound') is not True
    assert server.ledger.get(1, 'S001') == original
    assert submissions == [call_id]


def test_fw7_delayed_external_receipt_resumes_original_without_resubmission(
    tmp_path, monkeypatch, remote_registry, fixed_code
):
    root = _prepare_instance(tmp_path, execution_config=dict(
        executor='remote_execution:fixture', configuration=dict(max_seconds=60)))
    work, config, path = _bind_attempt(root, 1, c.build_job(root, 1, 'W', []),
        executor='remote_execution:fixture', exec_config=dict(max_seconds=60))
    server = _make_bridge_server(root, 1, 0, path, config)
    payload = work / 'code/payload.json'
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text('{"message":"late original binding"}', encoding='utf-8')
    submissions = []

    def interrupt_submit(executor, descriptor):
        submissions.append(descriptor.name)
        raise _SimulatedCrash('Accepted before the external acknowledgement')

    monkeypatch.setattr(DifferentExternalIdentity, 'submit', interrupt_submit)
    with pytest.raises(_SimulatedCrash):
        _send(server, 'S001', ['run', '--payload', 'code/payload.json', '--new-plan',
            '--declare', 'late-external', '--question', 'Reconcile the original provider execution',
            '--criterion', 'Resume the original without resubmission'])
    ledger = server.ledger
    call_id = ledger.get(1, 'S001')['call_id']
    directory = Path(config['record_dir']) / 'calls' / call_id
    accepted = c.read(directory / 'accepted.json')
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Recovery must not execute'))
    monkeypatch.setattr(DifferentExternalIdentity, 'status_details',
        lambda *args, **kwargs: pytest.fail('Resume must hand off provider polling'))
    monkeypatch.setattr(DifferentExternalIdentity, 'result',
        lambda *args, **kwargs: pytest.fail('Resume must not collect a result'))
    _, pending = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert pending['code'] == 2 and pending['result']['status'] == 'unknown'
    assert pending['result']['recovery']['original_call_bound'] is False
    assert pending['result']['handoff']['action'] == 'reconcile_or_stop'

    c.write(directory / 'submission.json', dict(call_id=call_id, external_run_id='provider-A',
        scope=config['scope'], mechanism_binding=accepted['mechanism_binding']))
    _, resumed = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    assert resumed['code'] == 2 and resumed['result']['status'] == 'unknown'
    assert resumed['result']['call_id'] == call_id and resumed['result']['accepted'] is True
    assert resumed['result']['recovery']['original_call_bound'] is True
    assert resumed['result']['handoff']['action'] == 'poll_original'
    assert submissions == [call_id]


def _fork_ledger_file_state(root):
    ledger_path = submission_ledger.ledger_path(root)
    paths = [
        ledger_path, Path(f'{ledger_path}-wal'), Path(f'{ledger_path}-shm'),
        Path(f'{ledger_path}-journal'), root / 'host-run.lock',
    ]
    state = {}
    for path in paths:
        if not path.exists():
            state[path.name] = None
            continue
        info = path.stat()
        state[path.name] = (
            path.read_bytes(), info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns, info.st_mode,
        )
    return state


def _reserve_fork_probe(ledger, ref, *, step=1):
    return ledger.reserve(
        step, ref, attempt=0, command='run',
        request_bytes=bridge._encoded(dict(
            submission_ref=ref, arguments=['run', '--script', 'code/original.py'],
        )),
        config_sha256=submission_ledger.canonical_sha256(dict(fixture='strict-fork-source')),
    )


def test_fw7_fork_guard_reads_clean_ledger_immutably_and_scopes_bound_originals(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    c.build_job(root, 1, 'W', [])
    (root / 'host-run.lock').touch(exist_ok=True)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    _reserve_fork_probe(ledger, 'S001')
    ledger.record_response(
        1, 'S001', state='caller_error', response_code=2,
        response_json=dict(status='caller_error', accepted=False, note='Input rejected before binding'),
    )
    original_query = submission_ledger.SubmissionLedger.unresolved_fork_runs
    guarded_queries = []
    connections = []
    original_connect = sqlite3.connect

    def guarded_query(self, steps):
        assert str(root) in fork_sources._guarded.get()
        guarded_queries.append(set(steps))
        return original_query(self, steps)

    def immutable_connect(database, *args, **kwargs):
        connections.append(str(database))
        assert kwargs.get('uri') is True
        assert '?mode=ro&immutable=1' in str(database)
        return original_connect(database, *args, **kwargs)

    before_clean = _fork_ledger_file_state(root)
    with monkeypatch.context() as observe:
        observe.setattr(submission_ledger.SubmissionLedger, 'unresolved_fork_runs', guarded_query)
        observe.setattr(sqlite3, 'connect', immutable_connect)
        assert fork_sources._unresolved_source_submissions(root, {1}) == []
    assert _fork_ledger_file_state(root) == before_clean
    assert len(connections) == 1

    _reserve_fork_probe(ledger, 'S002')
    call_id = '0001-ledger-only-original'
    ledger.bind_call(1, 'S002', call_id)
    assert not (experiment_client.record_directory(root, 1) / 'calls' / call_id / 'accepted.json').exists()
    before_pending = _fork_ledger_file_state(root)
    with monkeypatch.context() as observe:
        observe.setattr(submission_ledger.SubmissionLedger, 'unresolved_fork_runs', guarded_query)
        observe.setattr(sqlite3, 'connect', immutable_connect)
        assert fork_sources._unresolved_source_submissions(root, {1}) == [dict(
            code='unknown_managed_preparation', step=1,
            path=submission_ledger.LEDGER_RELATIVE_PATH,
        )]
        assert fork_sources._unresolved_source_submissions(root, {2}) == []
    assert _fork_ledger_file_state(root) == before_pending
    assert guarded_queries == [{1}, {1}, {2}]
    assert len(connections) == 3

    signature = submission_ledger._stat_signature(ledger.path)
    unstable = iter((signature, (*signature[:3], signature[3] + 1)))
    with monkeypatch.context() as observe:
        observe.setattr(submission_ledger, '_stat_signature', lambda _: next(unstable))
        observe.setattr(sqlite3, 'connect', immutable_connect)
        blocked = fork_sources._unresolved_source_submissions(root, {1})
    assert [row['code'] for row in blocked] == ['source_guard_unavailable']
    assert len(connections) == 4
    assert _fork_ledger_file_state(root) == before_pending


@pytest.mark.parametrize('with_shm', [False, True], ids=['wal-without-shm', 'wal-with-shm'])
def test_fw7_fork_guard_refuses_valid_wal_without_creating_or_modifying_sidecars(
    tmp_path, monkeypatch, execution_registry, with_shm
):
    root = _prepare_instance(tmp_path)
    c.build_job(root, 1, 'W', [])
    (root / 'host-run.lock').touch(exist_ok=True)
    ledger_path = submission_ledger.ledger_path(root)
    ledger = submission_ledger.SubmissionLedger(ledger_path)
    _reserve_fork_probe(ledger, 'S001')
    ledger.bind_call(1, 'S001', '0001-wal-original')
    wal_path = Path(f'{ledger_path}-wal')
    shm_path = Path(f'{ledger_path}-shm')

    # Capture a coherent idle database and a real committed WAL, then close its
    # writer before restoring those exact bytes as an orphan-sidecar fixture.
    writer = sqlite3.connect(str(ledger_path))
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute('UPDATE submissions SET updated_at = updated_at + 1 WHERE submission_ref = ?', ('S001',))
        writer.commit()
        database_bytes = ledger_path.read_bytes()
        wal_bytes = wal_path.read_bytes()
        shm_bytes = shm_path.read_bytes()
        assert len(wal_bytes) > 32
    finally:
        writer.close()
    ledger_path.write_bytes(database_bytes)
    wal_path.write_bytes(wal_bytes)
    wal_path.chmod(0o600)
    if with_shm:
        shm_path.write_bytes(shm_bytes)
        shm_path.chmod(0o600)
    else:
        shm_path.unlink(missing_ok=True)

    before = _fork_ledger_file_state(root)
    original_query = submission_ledger.SubmissionLedger.unresolved_fork_runs

    def guarded_query(self, steps):
        assert str(root) in fork_sources._guarded.get()
        return original_query(self, steps)

    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'unresolved_fork_runs', guarded_query)
    monkeypatch.setattr(
        sqlite3, 'connect',
        lambda *args, **kwargs: pytest.fail('Unsafe sidecars must be refused before opening SQLite'),
    )
    blocked = fork_sources._unresolved_source_submissions(root, {1})
    assert len(blocked) == 1
    assert blocked[0]['code'] == 'source_guard_unavailable'
    assert blocked[0]['path'] == submission_ledger.LEDGER_RELATIVE_PATH
    assert 'without writing' in blocked[0]['reason']
    assert _fork_ledger_file_state(root) == before
    assert shm_path.exists() is with_shm


# ---------------------------------------------------------------------------
# Fault Window 8: Old success recovered later after newer caller error -> ordered by submission_seq
# ---------------------------------------------------------------------------


def test_fw8_old_success_recovered_later_preserves_newer_terminal_caller_error_by_seq(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    _, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    clock = [1_700_000_000.0]
    monkeypatch.setattr(submission_ledger.time, 'time', lambda: clock[0])

    # T1: S001 (submission_seq=1) publishes memos/M001.json on disk, crashes before ledger seal.
    real_link = e.os.link

    def crash_after_memo_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name == 'memos':
            raise _SimulatedCrash('interrupted after memos/M001.json link')

    s1_args = ['memo', '--kind', 'next', '--text', 'Earlier committed memo']
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
    monkeypatch.setattr(e.os, 'link', crash_after_memo_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(e.os, 'link', real_link)

    row1_before = ledger.get(1, 'S001')
    assert row1_before['submission_seq'] == 1
    assert row1_before['state'] == 'dispatched'

    # T2 > T1: S002 (submission_seq=2) is a caller error (missing script).
    clock[0] = 1_700_000_100.0
    s2_args = ['run', '--script', 'code/does-not-exist.py']
    _, s2_reply = _send(server, 'S002', s2_args)
    assert s2_reply['code'] == 2
    assert s2_reply['result']['status'] == 'caller_error'
    assert s2_reply['result']['accepted'] is False

    row2 = ledger.get(1, 'S002')
    assert row2['submission_seq'] == 2
    assert row2['state'] == 'caller_error'

    # Before S001 recovery, terminal_caller_error already selects S002.
    before_recovery = bridge.terminal_caller_error(root, job, server.record)
    assert before_recovery is not None
    assert before_recovery['arguments'] == s2_args

    # T3 >> T2: Later, S001 is recovered via exp resume --submission-ref S001.
    # S001 transitions to completed with updated_at=T3 > row2['updated_at'],
    # while keeping submission_seq=1 < 2.
    clock[0] = 1_700_005_000.0
    _, s3_reply = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    assert s3_reply['code'] == 0
    assert s3_reply['result']['status'] == 'memo_recorded'
    assert s3_reply['result']['memo_id'] == 'M001'

    row1_after = ledger.get(1, 'S001')
    assert row1_after['state'] == 'completed'
    assert row1_after['submission_seq'] == 1
    assert row1_after['updated_at'] > row2['updated_at']

    # terminal_caller_error MUST still return S002 (ordered strictly by submission_seq).
    after_recovery = bridge.terminal_caller_error(root, job, server.record)
    assert after_recovery == before_recovery
    assert after_recovery['arguments'] == s2_args

    # Positive contrast: a genuinely newer succeeding effect (S004, seq=4 > 2) clears it.
    clock[0] = 1_700_006_000.0
    _, s4_reply = _send(server, 'S004', ['memo', '--kind', 'next', '--text', 'Newer effect clears error'])
    assert s4_reply['code'] == 0
    assert ledger.get(1, 'S004')['submission_seq'] > row2['submission_seq']
    assert bridge.terminal_caller_error(root, job, server.record) is None


# ---------------------------------------------------------------------------
# Fault Window 9: Same-version fork containing SQLite scientific artifact
# ---------------------------------------------------------------------------


def test_fw9_same_version_fork_excludes_ledger_and_delivers_sqlite_scientific_artifact(
    tmp_path, monkeypatch, execution_registry
):
    delivery_target = tmp_path / 'delivery-target'
    delivery_target.mkdir()
    delivery_policy = dict(
        closeout_a=dict(max_observed_tokens=1000, max_seconds=30),
        inflight_tokens=100,
        cleanup_seconds=5,
        submit_seconds=20,
        confirm_seconds=10,
        adapter=generic_delivery.descriptor(delivery_target),
    )
    parent = _prepare_instance(tmp_path, name='parent', delivery_policy=delivery_policy)

    # Step 1 (W): produces a real SQLite database at artifacts/results.sqlite
    # and registers it as a managed candidate via real code_versions + Local run.
    job1 = c.build_job(parent, 1, 'W', [])
    work1, config1, config_path1 = _bind_attempt(parent, 1, job1, attempt=0)
    server1 = _make_bridge_server(parent, 1, 0, config_path1, config1)

    script = work1 / 'code/make_db.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib, sqlite3\n'
        'db = pathlib.Path("artifacts/results.sqlite")\n'
        'conn = sqlite3.connect(str(db))\n'
        'conn.execute("CREATE TABLE metrics (k TEXT PRIMARY KEY, v REAL)")\n'
        'conn.execute("INSERT INTO metrics VALUES (\'accuracy\', 0.9875)")\n'
        'conn.commit()\n'
        'conn.close()\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "accuracy", "value": 0.9875, "direction": "max"}],\n'
        '    "outputs": [{"path": "artifacts/results.sqlite", "label": "SQLite results"}],\n'
        '    "candidates": [{"artifact": "artifacts/results.sqlite", "label": "SQLite candidate", "metric": "accuracy"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    _, run_reply = _send(
        server1,
        'S001',
        [
            'run',
            '--experiment-dir', 'experiments/sqlite_run',
            '--script', 'code/make_db.py',
            '--declare', 'sqlite_mech',
            '--question', 'Produce SQLite scientific database',
            '--criterion', 'Keep valid SQLite candidate',
        ],
    )
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    assert run_reply['result']['candidate_ids'] == ['W001-C001/artifacts/results.sqlite']

    retained_db = work1 / 'work/retained-experiments' / call_id / 'outputs/results.sqlite'
    expected_db_bytes = retained_db.read_bytes()
    assert expected_db_bytes.startswith(b'SQLite format 3\x00')

    # Keep a live WAL reader open while submitting S002 so -wal and -shm companion
    # files exist genuinely on disk alongside host-runtime/submission-ledger.sqlite,
    # and also populate .submission-staging for archive exclusion coverage.
    ledger_file = submission_ledger.ledger_path(parent)
    assert ledger_file.is_file()
    journal_path = Path(f'{ledger_file}-journal')
    wal_pin = sqlite3.connect(str(ledger_file))
    try:
        wal_pin.execute('SELECT count(*) FROM submissions').fetchone()
        _, memo_reply = _send(server1, 'S002', ['memo', '--kind', 'next', '--text', 'Keep WAL active'])
        assert memo_reply['code'] == 0
        wal_path = Path(str(ledger_file) + '-wal')
        shm_path = Path(str(ledger_file) + '-shm')
        assert wal_path.is_file()
        assert shm_path.is_file()

        staging = submission_ledger.SubmissionLedger(ledger_file).ensure_staging_dir()
        (staging / '.meta-leftover.staged').write_bytes(b'staged')

        # Seal Step 1 nominating the SQLite candidate, then seal Step 2 (W) as the fork cut.
        _seal_w_step(
            parent,
            1,
            dict(
                scientific_result='Produced verified SQLite results artifact.',
                limitations=['Deterministic fixture only.'],
                stage_intent='decision',
                candidate_nominations=dict(
                    representatives=[
                        dict(
                            mechanism_ref='w001.sqlite_mech',
                            candidate='W001-C001/artifacts/results.sqlite',
                            reason='SQLite scientific artifact',
                        )
                    ],
                    extras=[],
                    gaps=[],
                ),
            ),
        )
        job2 = c.build_job(parent, 2, 'W', [1])
        _bind_attempt(parent, 2, job2, attempt=0)
        _seal_w_step(
            parent,
            2,
            dict(scientific_result='Completed cut step.', limitations=['Fixture only.'], stage_intent='handoff'),
        )
        with controller._writer(parent):
            pass

        # The exact rollback-journal name is private even on a WAL installation.
        journal_path.write_bytes(b'fixture-journal-exclusion')
        # instance_archive must exclude the ledger companions with zero ledger gaps.
        archive_entries = list(instance_archive._inventory(parent, head=accepted_budget.read(parent)))
        excluded_reasons = {row['path']: row['reason'] for row in archive_entries if row['kind'] == 'excluded'}
        assert excluded_reasons['host-runtime/submission-ledger.sqlite'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/submission-ledger.sqlite-wal'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/submission-ledger.sqlite-shm'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/submission-ledger.sqlite-journal'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/.submission-staging'] == 'host_private_submission_staging'
        gap_paths = {row['path'] for row in archive_entries if row['kind'] == 'gap'}
        assert not (gap_paths & (set(submission_ledger.LEDGER_EXCLUDED_PATHS) | {submission_ledger.STAGING_RELATIVE_DIR}))

        # An active WAL reader pins both sidecars. The fork cannot prove a
        # zero-write read while they remain, and must leave the parent intact.
        child = tmp_path / 'child'
        fork_limits = dict(max_tokens=100_000, max_seconds=300, max_steps=6)
        pinned_state = _fork_ledger_file_state(parent)
        preview = fork_service.preview(parent, 2, child, budget=fork_limits)
        assert any(row['code'] == 'source_guard_unavailable' for row in preview['blockers'])
        with pytest.raises(fork_service.ForkError, match='without writing'):
            fork_service.create(
                parent, 2, child, budget=fork_limits, expected_preview_id=preview['preview_id'],
                operation_id='fork-sqlite-artifact-pinned',
            )
        assert _fork_ledger_file_state(parent) == pinned_state
        assert not child.exists()
    finally:
        journal_path.unlink(missing_ok=True)
        wal_pin.close()

    preview = fork_service.preview(parent, 2, child, budget=fork_limits)
    assert preview['blockers'] == []
    fork_service.create(
        parent, 2, child, budget=fork_limits, expected_preview_id=preview['preview_id'],
        operation_id='fork-sqlite-artifact',
    )

    # Assert forked child (manifest + inherited/ + child host-runtime) excludes ledger, -wal, -shm, staging.
    child_manifest = fork_sources.validate_manifest(child, full=True)
    for entry in child_manifest['entries']:
        assert not submission_ledger.is_excluded_path(entry['path'])
        assert not Path(entry['storage_path']).name.startswith('submission-ledger.sqlite')
    for excluded in (*submission_ledger.LEDGER_EXCLUDED_PATHS, submission_ledger.STAGING_RELATIVE_DIR):
        assert not (child / excluded).exists()
    for origin_key in child_manifest['origins']:
        inherited_hr = child / originals.FORK_DIRECTORY / 'inherited' / origin_key / 'host-runtime'
        for name in (
            'submission-ledger.sqlite',
            'submission-ledger.sqlite-wal',
            'submission-ledger.sqlite-shm',
            'submission-ledger.sqlite-journal',
            '.submission-staging',
        ):
            assert not (inherited_hr / name).exists()

    # Assert fork_sources._Closure and _validate_manifest explicitly reject ledger paths.
    closure = fork_sources._Closure()
    parent_owner = originals.node(parent, 1)
    for forbidden_path in (
        'host-runtime/submission-ledger.sqlite',
        'host-runtime/submission-ledger.sqlite-wal',
        'host-runtime/submission-ledger.sqlite-shm',
        'host-runtime/submission-ledger.sqlite-journal',
        'host-runtime/.submission-staging/tmp.staged',
    ):
        with pytest.raises(ValueError, match='submission ledger'):
            closure.add(parent_owner, forbidden_path)
        with pytest.raises(ValueError, match='submission ledger'):
            closure.reference(parent_owner, forbidden_path, proof=dict(size_bytes=1))
        bad_manifest = copy.deepcopy(child_manifest)
        bad_manifest['entries'].append(
            dict(
                origin_identity=child_manifest['source']['origin_identity'],
                path=forbidden_path,
                size_bytes=1,
                mode=0o400,
                storage_path='inherited/forbidden/' + forbidden_path,
                visibility='host_proof',
            )
        )
        with pytest.raises(ValueError, match='submission ledger'):
            fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_manifest)

    # Removing parent's private submission ledger must not affect child resolution or delivery.
    for path in (ledger_file, Path(str(ledger_file) + '-wal'), Path(str(ledger_file) + '-shm')):
        path.unlink(missing_ok=True)

    # Child completes Step 2, resolves and delivers artifacts/results.sqlite with exact bytes preserved.
    child_job2 = fork_runtime.build_selected_job(child, 2)
    c.write(child / 'host-started.json', budget.clock_stamp())
    budget.transition(child, 'advance', 'child delivery fixture')
    _bind_attempt(child, 2, child_job2, attempt=0)
    _seal_w_step(
        child,
        2,
        dict(scientific_result='Child step 2 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
    )

    child_sources = history.source_sequence(child, 3)
    receipts = [dict(step=j['step'], seal_ref=sha) for j, _, _, sha in child_sources]
    catalogue = delivery.catalogue_sources(child, receipts)
    assert len(catalogue['items']) == 1
    candidate_id = catalogue['items'][0]['candidate_id']

    frozen = delivery.freeze_sources(child, receipts, candidate_id=candidate_id)
    assert len(frozen['items']) == 1
    frozen_item = frozen['items'][0]
    assert frozen_item['candidate_id'] == candidate_id
    assert frozen_item['context']['candidate']['artifact'] == 'artifacts/results.sqlite'
    assert Path(frozen_item['objects']['artifact']['path']).read_bytes() == expected_db_bytes
    delivery.validate_sources(child, frozen)

    # Bind and invoke delivery on child (in-process promotion shim over real delivery._staged + delivery.invoke).
    budget.begin_closeout(child, 2, 3, 'deliver sqlite scientific artifact', delivery_sources=frozen)
    child_job3 = c.build_job(
        child, 3, 'A', [1, 2], purpose='closeout', source_cutoff=2, delivery_sources=frozen
    )
    record3 = execution.origin(child, 3)
    record3.mkdir(parents=True, exist_ok=True)
    slice3 = budget.accept_node(child, child_job3)
    intent3 = dict(
        step=3,
        task_ref=c.record_ref(child / 'jobs/003.json'),
        **(dict(budget_slice=slice3) if slice3 is not None else {}),
        **native.profiles.binding(c.settings(child), child_job3),
    )
    accepted_budget.accept_native(child, 3, record3, intent3)
    a_payload = dict(
        summary='Select inherited SQLite scientific candidate',
        scientific_result='Exact inherited SQLite artifact verified for local directory delivery.',
        limitations=['Deterministic fixture; no scientific qualification.'],
        implementation_selection=None,
        candidate_recommendation=candidate_id,
        selection_explanation=dict(
            criteria='Deliver the exact registered SQLite results artifact.',
            criteria_change=dict(
                status='unchanged',
                prior_criteria=None,
                changes=None,
                evidence=None,
                accepted_tradeoffs=None,
            ),
        ),
        progress_assessment=None,
        search_review=None,
        decision_request=None,
        portfolio_review=None,
        next_action='deliver',
        route_reason='Deliver SQLite scientific artifact from forked child',
    )
    meter3 = dict(input_tokens=8, cached_input_tokens=2, output_tokens=4)
    outcome_slice3 = (
        dict(budget.node_report(child, child_job3, intent3, meter3), usage_observed=True)
        if intent3.get('budget_slice') is not None
        else None
    )
    c.write(record3 / 'science-output.json', a_payload)
    c.write(record3 / 'usage.json', meter3)
    c.write(
        record3 / 'native-outcome.json',
        dict(
            returncode=0,
            stop_reason=None,
            native_started=False,
            cleanup='observed_group_cleaned',
            usage=native.usage(child),
            raw_ref=c.file_ref(record3 / 'science-output.json'),
            **(dict(budget_slice=outcome_slice3) if outcome_slice3 is not None else {}),
        ),
    )
    result3 = c.seal_result(child, 3)
    bound = delivery.binding(child, child_job3, result3)
    action_intent = budget.accept_action(
        child, 'submit', bound['operation_id'], bound['decision'], bound, 20
    )

    def local_directory_promote(spec, request, seconds, **kwargs):
        assert request['phase'] == 'promote'
        src_ref = request['object_refs']['artifact']
        src_path = Path(src_ref['path'])
        assert src_path.stat().st_size == src_ref['size_bytes']
        dest_dir = Path(request['target']['directory']) / request['operation_id']
        dest_dir.mkdir(parents=True, exist_ok=False)
        (dest_dir / 'artifact').write_bytes(src_path.read_bytes())
        return dict(
            operation_id=request['operation_id'],
            candidate_id=request['candidate_id'],
            artifact_ref=request['artifact_ref'],
            status='confirmed',
            note='exact_local_directory_delivery_confirmed',
        )

    monkeypatch.setattr(delivery, '_call', local_directory_promote)
    outcome = delivery.invoke(child, action_intent, 20)
    assert outcome['status'] == 'confirmed'
    assert outcome['cleanup_confirmed'] is True

    delivered_db = delivery_target / bound['operation_id'] / 'artifact'
    assert delivered_db.read_bytes() == expected_db_bytes
    verify_conn = sqlite3.connect(str(delivered_db))
    try:
        rows = verify_conn.execute("SELECT k, v FROM metrics WHERE k = 'accuracy'").fetchall()
    finally:
        verify_conn.close()
    assert rows == [('accuracy', 0.9875)]


# ---------------------------------------------------------------------------
# Process E2E Lane: Real forked worker_execution_bridge.serve() + subprocess exp CLI
# ---------------------------------------------------------------------------


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Requires fork-inherited launch callbacks')
def test_process_e2e_cli_run_register_collect_and_cross_attempt_resume(tmp_path, execution_registry):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job, attempt=0)

    script = work / 'code/experiment.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"e2e-candidate-bytes")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "loss", "value": 0.2, "direction": "min"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        rc1, decl = _run_exp_cli(
            submission_dir,
            ['research-declare', '--declare', 'baseline', '--question', 'Check E2E baseline'],
        )
        assert rc1 == 0 and decl['status'] == 'research_declared'
        assert decl['mechanism_ref'] == 'w001.baseline'

        rc2, run_out = _run_exp_cli(
            submission_dir,
            [
                'run',
                '--experiment-dir', 'experiments/e2e',
                '--script', 'code/experiment.py',
                '--mechanism', 'w001.baseline',
                '--question', 'Measure E2E loss',
                '--criterion', 'Keep if loss < 0.5',
            ],
        )
        assert rc2 == 0 and run_out['status'] == 'known_success'
        call_id = run_out['call_id']

        prior_slot = (submission_dir / 'submit.json').read_bytes()
        rc_caps, _ = _run_exp_cli(submission_dir, ['capabilities'])
        assert rc_caps == 0
        rc_query, queried = _run_exp_cli(submission_dir, ['query', '--call-id', 'C001'])
        assert rc_query == 0 and queried['call_id'] == call_id
        rc_lineage, _ = _run_exp_cli(submission_dir, ['lineage-status'])
        assert rc_lineage == 0
        assert (submission_dir / 'submit.json').read_bytes() == prior_slot

        rc3, reg_out = _run_exp_cli(
            submission_dir,
            [
                'register',
                '--call-id', call_id,
                '--artifact', 'artifacts/model.bin',
                '--label', 'E2E Candidate',
                '--metric', 'loss',
            ],
        )
        assert rc3 == 0 and reg_out['status'] == 'registered'
        assert reg_out['candidate_id'] == 'W001-C001/artifacts/model.bin'

        rc4, col_out = _run_exp_cli(submission_dir, ['collect', '--call-id', call_id])
        assert rc4 == 0 and col_out['status'] == 'collected'

        rc5, res_reg = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc5 == 0 and res_reg['status'] == 'registered'
        assert res_reg['candidate_id'] == reg_out['candidate_id']

        rc6, memo_out = _run_exp_cli(
            submission_dir,
            ['memo', '--kind', 'finding', '--ref', 'C001/artifacts/model.bin', '--text', 'E2E verified'],
        )
        assert rc6 == 0 and memo_out['status'] == 'memo_recorded'
        assert memo_out['memo_id'] == 'M001'

    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    rows_a0 = ledger.list_for_attempt(1, 0, read_only=True)
    assert [r['submission_ref'] for r in rows_a0] == ['S001', 'S002', 'S003', 'S004', 'S005', 'S006']
    assert [r['submission_seq'] for r in rows_a0] == [1, 2, 3, 4, 5, 6]
    call_dir = e.Records(config0).directory(call_id)
    assert len(e.call_registrations(call_dir, call_id=call_id, scope=config0['scope'])) == 1

    # Restart native process into Attempt 1 and verify cross-attempt CLI resume preserves budget & call_id.
    prior_meter = dict(input_tokens=200, cached_input_tokens=40, output_tokens=50)
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1, prior_meter=prior_meter)
    usage_before = native.usage(root)

    def forbid_launch(*args, **kwargs):
        raise AssertionError('Attempt 1 CLI resume must not launch a second execution')

    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=forbid_launch
    ) as submission_dir:
        rc_run, res_run = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S002'])
        assert rc_run == 2 and res_run['status'] == 'unknown'
        assert res_run['call_id'] == call_id
        assert res_run['handoff']['action'] == 'reconcile_or_stop'
        assert res_run['recovery']['attempt'] == 0
        assert res_run['recovery']['current_attempt_match'] is False
        assert res_run['recovery']['original_call_bound'] is True

        rc_r, res_reg_a1 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc_r == 0 and res_reg_a1['status'] == 'registered'
        assert res_reg_a1['candidate_id'] == reg_out['candidate_id']
        assert res_reg_a1['recovery']['attempt'] == 0

        rc_m, res_memo_a1 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S006'])
        assert rc_m == 0 and res_memo_a1['status'] == 'memo_recorded'
        assert res_memo_a1['memo_id'] == 'M001'
        assert res_memo_a1['recovery']['attempt'] == 0

        rc_bad, bad = _run_exp_cli(submission_dir, ['query', '--call-id', '--'])
        assert rc_bad == 2 and bad['status'] == 'caller_error'

    assert len(e.Records(config1).calls()) == 1
    assert native.usage(root) == usage_before


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Requires a fork-inherited local launcher')
def test_process_e2e_cli_interrupted_publication_recovery_via_serve(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    record_dir = Path(config['record_dir'])

    script = work / 'code/run.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"e2e-interrupted-model")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "score", "value": 0.9, "direction": "max"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    # S001: Real exp run via forked bridge.serve() + real subprocess exp CLI.
    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        rc1, run_out = _run_exp_cli(
            submission_dir,
            [
                'run',
                '--experiment-dir', 'experiments/run1',
                '--script', 'code/run.py',
                '--declare', 'first',
                '--question', 'Initial run',
                '--criterion', 'Keep valid artifact',
            ],
        )
        assert rc1 == 0 and run_out['status'] == 'known_success'
        call_id = run_out['call_id']

    # Inject three interrupted post-commit publications (register, memo, research-declare)
    # where staged os.link succeeds on disk before ledger seal & head update.
    server = _make_bridge_server(root, 1, 0, config_path, config)
    real_link = e.os.link

    def crash_after_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name in {'registrations', 'memos', 'research'}:
            raise _SimulatedCrash(f'interrupted right after os.link to {dst}')

    s2_raw = bridge._encoded(
        dict(
            submission_ref='S002',
            arguments=[
                'register',
                '--call-id', call_id,
                '--artifact', 'artifacts/model.bin',
                '--label', 'Recovered via serve',
                '--metric', 'score',
            ],
        )
    )
    s3_raw = bridge._encoded(
        dict(
            submission_ref='S003',
            arguments=['memo', '--kind', 'next', '--text', 'Recovered memo via serve'],
        )
    )
    s4_raw = bridge._encoded(
        dict(
            submission_ref='S004',
            arguments=['research-declare', '--declare', 'second', '--question', 'Recovered rev 2?'],
        )
    )

    monkeypatch.setattr(e.os, 'link', crash_after_link)
    for raw in (s2_raw, s3_raw, s4_raw):
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw)
    monkeypatch.setattr(e.os, 'link', real_link)

    # Leave S004 in submit.json as an unacknowledged retained request at bridge restart.
    bridge._publish(work / bridge.SUBMISSION_DIRECTORY / 'submit.json', s4_raw)
    assert c.read(record_dir / 'research.json')['revision'] == 1
    assert (record_dir / 'research/000002.json').is_file()

    # Restart real forked bridge.serve(): retained S004 settles at startup (repairing
    # research.json to revision 2), and real subprocess exp resume recovers S002/S003/S004.
    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        assert c.read(record_dir / 'research.json')['revision'] == 2

        rc_s2, rec_s2 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S002'])
        assert rc_s2 == 0 and rec_s2['status'] == 'registered'
        assert rec_s2['candidate_id'] == 'W001-C001/artifacts/model.bin'

        rc_s3, rec_s3 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc_s3 == 0 and rec_s3['status'] == 'memo_recorded'
        assert rec_s3['memo_id'] == 'M001'

        rc_s4, rec_s4 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S004'])
        assert rc_s4 == 0 and rec_s4['status'] == 'research_declared'
        assert rec_s4['mechanism_ref'] == 'w001.second'
        assert rec_s4['research']['revision'] == 2

    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    for ref in ('S002', 'S003', 'S004'):
        assert ledger.get(1, ref)['state'] == 'completed'
    call_dir = e.Records(config).directory(call_id)
    assert len(e.call_registrations(call_dir, call_id=call_id, scope=config['scope'])) == 1
    assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json', '000002.json']
