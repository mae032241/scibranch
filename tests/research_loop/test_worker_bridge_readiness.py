"""Retained startup ordering, without a provider, native launcher or solver.

The old-order counterexample deliberately schedules the real retained handler
between the real alias inventory and its recheck. It is not a historical-red
reproduction. Only the explicitly marked tests fork an inert bridge process.
"""
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from execution_fixtures import execution_registry
from scidiscovery.operations.execution import LocalFileDescriptor
from scidiscovery.research_loop import controller, contracts as c, experiments as e
from scidiscovery.research_loop import experiment_client, managed_wait, protocol
from scidiscovery.research_loop import shared_input_views as views, submission_ledger
from scidiscovery.research_loop import worker_execution_bridge as bridge


class FiniteStop:
    def __init__(self, polls=0):
        self.polls = polls
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, timeout):
        assert timeout == .1
        if self.stopped or not self.polls:
            return True
        self.polls -= 1
        return False


def forbidden(*args, **kwargs):
    pytest.fail('Retained reconciliation must not dispatch or discover new calls')


@pytest.fixture
def server(tmp_path, monkeypatch, execution_registry):
    def no_process(*args, **kwargs):
        pytest.fail('Readiness fixtures must not launch native, solver or other subprocesses')
    monkeypatch.setattr(subprocess, 'Popen', no_process)
    monkeypatch.setattr(subprocess, 'run', no_process)
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Inert retained-bridge startup ordering fixture.\n')
    root = tmp_path / 'instance'
    # Produce the current accepted prefix, original globals and material fields
    # through their owners. The canonical registry supplies source EntryPoint
    # metadata only; neither this native declaration nor local execution runs.
    controller.prepare(root, objective, public, ['NativeDummyCLI'],
        max_tokens=1000, max_seconds=60, max_steps=2,
        model='fixture', reasoning_effort='high', search_policy=None,
        experiment_mode='local')
    job = c.build_job(root, 1, 'W', [])
    work = c.workspace(root, 1)
    directory = work / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(parents=True)
    (work / 'inputs').mkdir(exist_ok=True)
    source = work / 'inputs/protected.txt'
    source.write_bytes(b'exact protected original\n')
    source.chmod(0o400)
    record = root / 'native-evidence/001/continuations/001'
    record.mkdir(parents=True)
    ledger_path = submission_ledger.ledger_path(root)
    configuration = dict(record_dir=str(root / 'private/records'), native_attempt=dict(number=1),
        scope=dict(step=1, role='W', handoff_protocol=protocol.CURRENT))
    value = SimpleNamespace(root=root, job=job, work=work, directory=directory, record=record,
        ledger_path=ledger_path, diagnostic=record / 'diagnostic.json', protected=source,
        client=dict(step=1, attempt=1), configuration=configuration,
        identity=dict(path=str(root / 'jobs/001.json')), stop=FiniteStop(), launch=forbidden)
    value.response_calls = bridge._response_calls
    # Isolate configuration loading, not claim proofs, cached-result verification,
    # publication, or alias acceptance. No scientific execution is accepted here.
    monkeypatch.setattr(bridge, '_configuration', lambda selected: selected.configuration)
    monkeypatch.setattr(bridge, '_execute', forbidden)
    monkeypatch.setattr(bridge, '_response_calls', forbidden)
    monkeypatch.setattr(e, 'main', forbidden)
    return value


def seed(server, *, known=True, arguments=None):
    request = dict(submission_ref='S001', arguments=arguments or ['capabilities'])
    raw = bridge._encoded(request)
    command = bridge._request_command(request['arguments'])
    ledger = bridge._server_ledger(server)
    config_sha256 = bridge._server_config_sha256(server)
    created, row = ledger.reserve(
        1,
        request['submission_ref'],
        attempt=server.client['attempt'],
        command=command,
        request_bytes=raw,
        config_sha256=config_sha256,
    )
    assert created
    result = dict(capabilities=[])
    response = dict(code=0, result=result, submission_ref='S001', request=request)
    if known:
        row = ledger.record_response(
            1,
            request['submission_ref'],
            state='completed',
            response_code=0,
            response_json=submission_ledger._dumps_json(result),
            result_ref=dict(kind='readonly'),
        )
    bridge._publish(server.directory / 'submit.json', raw)
    bridge._publish(server.directory / 'response.json', bridge._encoded(response))
    return raw, row


def mount_facts(server):
    # A prepared job needs no fabricated native intent/attempt or source scope.
    # Load its exact original/material facts through the production owner, then
    # feed them to the real Pi inventory alongside the explicit protected path.
    sources = views.load_source_facts(server.root, server.job, server.work)
    selected_code = views.materialize_selected_code(server.root,
        views.selected_code_from_facts(sources))
    return views.load_pi_mount_facts(server.root, server.job, server.work,
        protected_paths=[server.protected], source_facts=sources,
        selected_code=selected_code)


def after_workspace_walk(monkeypatch, server, action):
    original = views._Inventory.walk
    fired = []
    def walk(inventory, path):
        yield from original(inventory, path)
        if path == server.work:
            assert not fired
            fired.append(True)
            action()
    monkeypatch.setattr(views._Inventory, 'walk', walk)
    return fired


def test_old_ready_first_schedule_rejects_legitimate_cached_response(server, monkeypatch):
    raw, seeded_row = seed(server)
    reply = server.directory / 'response.json'
    original = e.proof(reply)
    expected_reply = bridge._encoded(dict(
        code=seeded_row['response_code'],
        result=seeded_row['response'],
        submission_ref='S001',
        request=seeded_row['request'],
    ))
    events = []
    def retained_replacement():
        events.append('retained')
        bridge._watch(server, FiniteStop(), raw)
        assert reply.read_bytes() == expected_reply
        assert e.proof(reply)['file_stat'][:2] != original['file_stat'][:2]
    fired = after_workspace_walk(monkeypatch, server, retained_replacement)
    # This is the old process's ready -> parent inventory -> initial _watch
    # schedule, forced without threads, sleeps, subprocesses or fake valpasses.
    events.append('ready')
    with pytest.raises(e.UnsupportedExecution, match='workspace alias changed during launch inventory'):
        mount_facts(server)
    assert fired == [True] and events == ['ready', 'retained']
    assert bridge._server_ledger(server).get(1, 'S001') == seeded_row


def test_watch_settles_atomic_cached_publish_before_ready_and_deduplicates(server, monkeypatch):
    raw, seeded_row = seed(server)
    reply = server.directory / 'response.json'
    before = e.proof(reply)
    expected_reply = bridge._encoded(dict(
        code=seeded_row['response_code'],
        result=seeded_row['response'],
        submission_ref='S001',
        request=seeded_row['request'],
    ))
    calls = []
    handle = bridge._handle
    def tracked(selected, message, *, retained=False):
        calls.append((message, retained))
        handle(selected, message, retained=retained)
    monkeypatch.setattr(bridge, '_handle', tracked)
    observations = []
    def ready():
        assert calls == [(raw, True)]
        assert reply.read_bytes() == expected_reply
        assert e.proof(reply)['file_stat'][:2] != before['file_stat'][:2]
        facts = mount_facts(server)
        assert str(server.protected) in facts['mappings']
        observations.append(e.proof(reply))
    bridge._watch(server, FiniteStop(polls=3), raw, on_ready=ready)
    assert len(observations) == 1 and e.proof(reply) == observations[0]
    assert calls == [(raw, True)]  # Unchanged retained bytes never become fresh.
    assert bridge._server_ledger(server).get(1, 'S001') == seeded_row
    assert not (server.root / 'private/worker-submissions').exists()
    assert not (server.root / 'host-runtime/worker-submissions').exists()


def test_submission_survives_directory_sync_failure_with_exact_reference(tmp_path, monkeypatch):
    sync = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('directory sync failed')
        sync(fd)
    monkeypatch.setattr(os, 'fsync', fail_directory)
    result = bridge._client(tmp_path, ['run', '--script', 'one.py'], deadline=time.monotonic()+1)['result']
    original = c.read(tmp_path / 'submit.json')
    assert result['status'] == 'unknown' and result['submission_ref'] == original['submission_ref']
    assert result['handoff']['action'] == 'reconcile_or_stop'


def test_missing_observation_request_cannot_authorize_fallback(tmp_path, monkeypatch):
    def lose_request(path, data):
        request = json.loads(data)
        publish(path.with_name('observation-response.json'), bridge._encoded(
            dict(nonce=request['nonce'], request=request, fallback=True)))
    publish = bridge._publish
    monkeypatch.setattr(bridge, '_publish', lose_request)
    monkeypatch.setattr(time, 'sleep', lambda *_: pytest.fail('Lost request cannot become verifiable by waiting'))
    result = bridge._client(tmp_path, ['capabilities'], deadline=time.monotonic()+1)['result']
    assert result['status'] == 'unknown' and not (tmp_path / 'submit.json').exists()


def test_damaged_response_blocks_new_work_until_original_is_republished(server):
    original, row = seed(server)
    directory = server.directory
    bridge._publish(directory / 'response.json', b'')
    blocked = bridge._client(directory, ['resume', '--submission-ref', 'S010'], deadline=time.monotonic() + 1)['result']
    assert blocked['status'] == 'unknown' and blocked['submission_ref'] == 'S010'
    assert blocked['blocking_submission_ref'] == 'S001'
    assert (directory / 'submit.json').read_bytes() == original
    bridge._watch(server, FiniteStop(), original)
    assert c.read(directory / 'response.json')['result'] == row['response']
    assert bridge._server_ledger(server).get(1, 'S001') == row


def test_failed_observation_publication_answers_same_nonce_without_replay(server, monkeypatch):
    request = dict(nonce='a' * 32, arguments=['capabilities'])
    calls = []
    def observe(selected, arguments):
        calls.append(arguments)
        return dict(code=0, result={})
    publish = bridge._publish
    failures = [OSError('interrupted reply')]
    def publish_reply(path, data):
        if failures:
            raise failures.pop()
        publish(path, data)
    monkeypatch.setattr(bridge, '_observe', observe)
    monkeypatch.setattr(bridge, '_publish', publish_reply)
    bridge._watch(server, FiniteStop(polls=3), None, on_ready=lambda:
        publish(server.directory / 'observation-request.json', bridge._encoded(request)))
    reply = c.read(server.directory / 'observation-response.json')
    assert reply['request'] == request and reply['nonce'] == request['nonce']
    assert reply['result']['status'] == 'unknown' and calls == [request['arguments']]
    assert not (server.directory / 'submit.json').exists()


def test_watch_without_initial_signals_ready_once(server):
    ready = []
    bridge._watch(server, FiniteStop(polls=3), None, on_ready=lambda: ready.append(True))
    assert ready == [True]
    assert not (server.directory / 'response.json').exists()


@pytest.mark.parametrize('state', ['unknown', 'unclaimed', 'damaged'])
def test_retained_unknown_or_error_never_grants_fresh_dispatch(server, state):
    raw, _ = seed(server, known=False, arguments=['research-declare'])
    ledger = bridge._server_ledger(server)
    if state == 'unclaimed':
        conn = sqlite3.connect(str(server.ledger_path))
        try:
            with conn:
                conn.execute('DELETE FROM submissions WHERE step = 1 AND submission_ref = ?', ('S001',))
        finally:
            conn.close()
    elif state == 'damaged':
        other = bridge._encoded(dict(submission_ref='S001', arguments=['capabilities'])).decode('utf-8')
        conn = sqlite3.connect(str(server.ledger_path))
        try:
            with conn:
                conn.execute(
                    'UPDATE submissions SET request_json = ?, request_sha256 = ? WHERE step = 1 AND submission_ref = ?',
                    (other, submission_ledger.raw_sha256(other.encode('utf-8')), 'S001'),
                )
        finally:
            conn.close()
    before_row = ledger.get(1, 'S001')
    responses = []
    publications = []
    def ready():
        responses.append(json.loads((server.directory / 'response.json').read_bytes()))
        publications.append(e.proof(server.directory / 'response.json'))
    bridge._watch(server, FiniteStop(polls=3), raw, on_ready=ready)
    assert len(responses) == 1
    assert e.proof(server.directory / 'response.json') == publications[0]
    response = responses[0]
    assert response['submission_ref'] == 'S001'
    assert response['request'] == json.loads(raw)
    assert response['result']['status'] == ('integrity_error' if state == 'damaged' else 'unknown')
    if state == 'unclaimed':
        row = ledger.get(1, 'S001')
        assert row is not None and row['state'] == 'unknown'
        assert row['call_id'] is None and row['result_ref'] is None
    else:
        assert ledger.get(1, 'S001') == before_row
    assert not (server.root / 'private/worker-submissions').exists()
    assert not (server.root / 'host-runtime/worker-submissions').exists()


@pytest.mark.parametrize('failure', ['stop', 'exception'])
def test_unsettled_or_stopped_watch_does_not_signal_ready(server, monkeypatch, failure):
    raw, _ = seed(server)
    ready = []
    handle = bridge._handle
    def interrupted(selected, message, *, retained=False):
        if failure == 'exception':
            raise RuntimeError('retained startup failed')
        handle(selected, message, retained=retained)
        selected.stop.set()
    monkeypatch.setattr(bridge, '_handle', interrupted)
    if failure == 'exception':
        with pytest.raises(RuntimeError, match='retained startup failed'):
            bridge._watch(server, server.stop, raw, on_ready=lambda: ready.append(True))
    else:
        bridge._watch(server, server.stop, raw, on_ready=lambda: ready.append(True))
    assert ready == []


def test_invalid_initial_frame_does_not_signal_ready(server):
    ready = []
    with pytest.raises(ValueError):
        bridge._watch(server, FiniteStop(), b'{', on_ready=lambda: ready.append(True))
    assert ready == []


def test_retained_publication_failure_does_not_signal_ready(server, monkeypatch):
    raw, seeded_row = seed(server)
    publish = bridge._publish
    def failed_publish(path, data):
        if path == server.directory / 'response.json':
            raise OSError('retained publication failed')
        publish(path, data)
    monkeypatch.setattr(bridge, '_publish', failed_publish)
    ready = []
    with pytest.raises(OSError, match='retained publication failed'):
        bridge._watch(server, FiniteStop(), raw, on_ready=lambda: ready.append(True))
    assert ready == [] and bridge._server_ledger(server).get(1, 'S001') == seeded_row


def test_protected_source_replacement_after_ready_still_fails_closed(server, monkeypatch):
    raw, _ = seed(server)
    ready = []
    def replace_protected():
        assert ready == [True]
        bridge._publish(server.protected, b'exact protected original\n')
    fired = after_workspace_walk(monkeypatch, server, replace_protected)
    def inventory():
        ready.append(True)
        mount_facts(server)
    with pytest.raises(e.UnsupportedExecution, match='workspace alias changed during launch inventory'):
        bridge._watch(server, FiniteStop(), raw, on_ready=inventory)
    assert fired == [True]


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Bridge lifecycle uses Linux process identities')
@pytest.mark.parametrize('completion', ['known', 'exception', 'stop'])
def test_real_bridge_ready_fd_follows_retained_settlement(server, monkeypatch, completion):
    """Exercise _bridge_process itself: moving only _watch cannot satisfy this."""
    raw, seeded_row = seed(server)
    expected_reply = bridge._encoded(dict(
        code=seeded_row['response_code'],
        result=seeded_row['response'],
        submission_ref='S001',
        request=seeded_row['request'],
    ))
    entered = server.record / 'retained-entered'
    release = server.record / 'release-retained'
    server.stop = threading.Event()
    handle = bridge._handle
    def blocked(selected, message, *, retained=False):
        assert retained is True
        entered.touch()
        deadline = time.monotonic() + 3
        while not release.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('parent did not release retained fixture')
            time.sleep(.01)
        if completion == 'exception':
            raise RuntimeError('retained fixture failed')
        handle(selected, message, retained=retained)
        if completion == 'stop':
            selected.stop.set()
    monkeypatch.setattr(bridge, '_handle', blocked)
    read_ready, write_ready = os.pipe()
    parent_pid = os.getpid()
    pid = os.fork()
    if pid == 0:
        os.close(read_ready)
        bridge._bridge_process(server, raw, parent_pid, write_ready)
    os.close(write_ready)
    reaped = False
    try:
        deadline = time.monotonic() + 2
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert entered.exists(), 'Bridge did not reach retained reconciliation'
        assert not select.select([read_ready], [], [], 0)[0], 'Readiness preceded reconciliation'
        release.touch()
        assert select.select([read_ready], [], [], 3)[0], 'Readiness descriptor was not settled'
        assert os.read(read_ready, 1) == (b'1' if completion == 'known' else b'')
        if completion == 'known':
            assert (server.directory / 'response.json').read_bytes() == expected_reply
    finally:
        release.touch()
        try:
            os.kill(pid, signal.SIGUSR1)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                reaped = True
                break
            time.sleep(.01)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(read_ready)
    assert reaped, 'Forced termination is not a positive bridge cleanup receipt'
    bridge.stopped(server.record, server.identity)
    if completion == 'exception':
        assert c.read(server.diagnostic)['error'] == 'RuntimeError'


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Lost-helper recovery uses a real forked client')
@pytest.mark.parametrize('interruption', ['before_reply', 'after_reply'])
def test_lost_helper_recovers_exact_run_before_and_after_another_slot(server, monkeypatch, interruption):
    """Keep the real slot, claim, accepted-record and recovery verification path."""
    server.observational_status = True
    capability = experiment_client.same_turn_wait_capability()
    public = e._public_capabilities(SimpleNamespace(capabilities=lambda: (capability,)))
    body = dict(record_dir=str(server.root / 'private/records'),
        scope=protocol.stage_scope(server.root, server.job), admission=dict(version=1, mode='hard'),
        max_seconds=10, native_attempt=dict(number=1, execution_key=server.identity))
    server.configuration = dict(body, execution_interface=dict(version=e.VERSION,
        executor='inert_receipt:experiment', config_record=body,
        terminal_evidence='adapter_result', capabilities=dict(query=True), public_capabilities=public))
    records = e.Records(server.configuration)
    source = server.work / 'inert.py'
    source.write_text("print('inert fixture')\n")
    descriptor = LocalFileDescriptor(name='original-call', local_path=str(source),
        size_bytes=source.stat().st_size, media_type='text/x-python')
    accepted = threading.Event()
    release = threading.Event()
    launches = []
    def execute(selected, arguments, **kwargs):
        if arguments[:1] == ['resume']:
            return bridge._recover_submission(selected, arguments)
        if arguments[:1] == ['run']:
            assert not launches, 'Recovery dispatched the original experiment twice'
            original = records.accept(descriptor, dict(parent=dict(candidate_id=None)),
                selected.configuration['execution_interface'])
            records.bind_external(original['call_id'], 'native-original', 'running')
            launches.append(original['call_id'])
            accepted.set()
            if interruption == 'before_reply':
                assert release.wait(3), 'Parent did not release the original host response'
            return dict(code=2, result=dict(call_id=original['call_id'], status='submitted'))
        assert arguments == ['query', '--call-id', descriptor.name]
        return dict(code=0, result=dict(call_id=descriptor.name, state='running'))
    monkeypatch.setattr(bridge, '_execute', execute)
    monkeypatch.setattr(bridge, '_response_calls', server.response_calls)
    stop = threading.Event()
    server.stop = stop
    errors = []
    def watch():
        try:
            bridge._watch(server, stop, None)
        except BaseException as error:
            errors.append(error)
    sleeping = server.record / 'helper-poll-sleep'
    helper_error = server.record / 'helper-error'
    arguments = ['run', '--script', str(source)]
    helper = os.fork()
    if helper == 0:
        sleep = time.sleep
        def mark_poll(seconds):
            if seconds >= 1:
                sleeping.touch()
            sleep(seconds)
        bridge.time.sleep = mark_poll
        try:
            bridge.client(server.directory, arguments, allow_early_receipt=True, wait_seconds=10)
        except BaseException as error:
            helper_error.write_text(repr(error))
        os._exit(70)
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    reaped = False
    try:
        assert accepted.wait(3), 'The original submission was not accepted'
        if interruption == 'after_reply':
            deadline = time.monotonic() + 3
            while not sleeping.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert sleeping.exists(), helper_error.read_text() if helper_error.exists() else 'Helper never reached unlocked polling'
        else:
            row = submission_ledger.SubmissionLedger(server.ledger_path).get(1, 'S001')
            assert row is not None and row['state'] == 'pending' and row['response'] is None
        # The exact reference is available before the lost first reply.
        assert json.loads((server.directory / 'submit.json').read_bytes())['submission_ref'] == 'S001'
        os.kill(helper, signal.SIGKILL)
        os.waitpid(helper, 0)
        reaped = True
        release.set()
        recovered = bridge.client(server.directory, ['resume', '--submission-ref', 'S001'], allow_early_receipt=True, wait_seconds=0)
        assert recovered['result']['call_id'] == descriptor.name
        if 'recovery' in recovered['result']:
            assert recovered['result']['recovery'] == dict(submission_ref='S001', attempt=1,
                current_attempt_match=True, original_call_bound=True, same_turn_wait=True)
        else:
            assert interruption == 'before_reply'
            assert recovered['result']['status'] == 'submitted'
            assert recovered['result']['handoff']['action'] == 'poll_original'
        assert launches == [descriptor.name]
        ledger = submission_ledger.SubmissionLedger(server.ledger_path)
        original_row = ledger.get(1, 'S001')
        assert original_row is not None and original_row['state'] == 'dispatched'
        assert original_row['call_id'] == descriptor.name
        assert not (server.root / 'private/worker-submissions').exists()
        assert not (server.root / 'host-runtime/worker-submissions').exists()
        prior_slot = (server.directory / 'submit.json').read_bytes()
        prior_rows = ledger.list_for_attempt(1, 1, read_only=True)
        queried = bridge.client(server.directory, ['query', '--call-id', descriptor.name], allow_early_receipt=True, wait_seconds=0)
        assert queried['result']['state'] == 'running'
        assert queried['result']['call_id'] == descriptor.name
        assert 'submission_ref' not in queried['result']
        assert (server.directory / 'submit.json').read_bytes() == prior_slot
        assert ledger.list_for_attempt(1, 1, read_only=True) == prior_rows
        # Observing the original call cannot erase its exact run receipt.
        recovered_again = bridge.client(server.directory, ['resume', '--submission-ref', 'S001'], allow_early_receipt=True, wait_seconds=0)
        assert recovered_again['result']['call_id'] == descriptor.name
        assert recovered_again['result']['recovery']['current_attempt_match'] is True
        assert ledger.get(1, 'S001') == original_row
        assert records.external(descriptor.name) == 'native-original'
        assert launches == [descriptor.name] and not errors
    finally:
        release.set()
        if not reaped:
            try:
                os.kill(helper, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(helper, 0)
        stop.set()
        watcher.join(3)
    assert not watcher.is_alive() and not errors


@pytest.mark.parametrize('requested',['S001','S010'])
def test_expired_resume_keeps_requested_reference_separate_from_pending_slot(server,monkeypatch,requested):
    pending=dict(submission_ref='S010',arguments=['query','--call-id','call-B'])
    bridge._publish(server.directory/'submit.json',bridge._encoded(pending))
    monkeypatch.setattr(bridge.time,'monotonic',lambda:2.)
    monkeypatch.setattr(bridge,'_await_response',lambda *args:dict(code=0,
        result=dict(status='running',call_id='call-B',submission_ref='S010')))
    response=bridge._client(server.directory,['resume','--submission-ref',requested],deadline=1.)
    result=response['result']
    assert result['submission_ref']==requested
    if requested=='S001':
        assert result['status']=='unknown' and result['blocking_submission_ref']=='S010'
        assert 'call_id' not in result and 'recovery' not in result
    else:
        assert result['call_id']=='call-B' and 'blocking_submission_ref' not in result
    assert c.read(server.directory/'submit.json')==pending


@pytest.mark.parametrize('adapter_wait,task_wait,command,status,state,code,reason,expected_collect', [
    (True, False, 'run', 'known_success', None, 0, 'original_terminal_unverified', True),
    (False, True, 'run', 'known_success', None, 0, 'original_terminal_unverified', True),
    (False, True, 'run', 'known_failed', None, 1, 'original_terminal_unverified', True),
    (False, True, 'query', None, 'succeeded', 0, 'original_terminal_unverified', True),
    (False, True, 'query', None, 'failed', 0, 'original_terminal_unverified', True),
    (False, True, 'query', 'known_success', 'known_success', 0, 'original_terminal_unverified', True),
    (False, True, 'query', 'unavailable', 'succeeded', 2, 'original_terminal_unverified', False),
    (False, True, 'query', 'unavailable', 'succeeded', 0, 'original_terminal_unverified', False),
    (False, True, 'query', 'running', 'succeeded', 0, 'original_terminal_unverified', False),
    (False, True, 'query', 'known_success', 'succeeded', 0, 'original_operation_unavailable', False),
    (False, True, 'reconcile', 'known_success', 'known_success', 0, 'original_terminal_unverified', False),
])
def test_client_collects_one_current_terminal_observation_and_returns_refusal(
        monkeypatch,tmp_path,adapter_wait,task_wait,command,status,state,code,reason,expected_collect):
    calls=[]
    terminal=dict(code=code,result=dict(call_id='call-A',
        **(dict(status=status) if status is not None else {}),
        **(dict(state=state) if state is not None else {}),
        handoff=dict(action='reconcile_or_stop',reason=reason,
            **(dict(same_turn_wait=True) if adapter_wait else {}))))
    refused=dict(code=2,result=dict(status='unavailable',accepted=True,state='known_success',call_id='call-A',
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified',same_turn_wait=True)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments)
        assert len(calls)<=2
        return terminal if len(calls)==1 else refused
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    response=bridge.client(tmp_path,[command,'--call-id','call-A'],allow_early_receipt=True, wait_seconds=10.,same_turn_wait=task_wait)
    assert calls==[[command,'--call-id','call-A']]+([['collect','--call-id','call-A']] if expected_collect else [])
    assert response['result']['status']==('unavailable' if expected_collect else status)


def test_early_receipt_requires_trial_opt_in_before_submission(monkeypatch,tmp_path):
    monkeypatch.setattr(bridge,'_client_rpc',forbidden)
    with pytest.raises(e.CallerError):
        bridge.client(tmp_path,['run','--script','inert.py'],wait_seconds=0.)


@pytest.mark.parametrize('prefix',[
    [],['--same-turn-wait'],['--same-turn-wait','--'],
    ['--same-turn-wait','--','--allow-early-receipt'],
])
def test_worker_wait_option_cannot_enable_its_own_trial(monkeypatch,tmp_path,capsys,prefix):
    monkeypatch.setattr(bridge,'_client_rpc',forbidden)
    assert bridge.main(['--submission-directory',str(tmp_path),*prefix,
        'run','--script','inert.py','--wait-seconds','0'])==2
    shown=json.loads(capsys.readouterr().out)
    assert shown['status']=='caller_error' and shown['accepted'] is False


def test_first_rpc_silent_transport_returns_exact_unknown_after_existing_bound(server,monkeypatch):
    clock=dict(now=100.);publications=[]
    publish=bridge._publish
    def tracked(path,data):
        publications.append(path);publish(path,data)
    monkeypatch.setattr(bridge,'_publish',tracked)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['now'])
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:clock.update(now=clock['now']+1000.))
    response=bridge.client(server.directory,['run','--script','inert.py'])
    assert clock['now']>100.+bridge.WAIT_SECONDS
    assert response['result']['status']=='unknown'
    assert response['result']['submission_ref']=='S001'
    assert response['result']['handoff']['reason']=='original_submission_response_pending'
    assert publications==[server.directory/'submit.json']
    assert c.read(server.directory/'submit.json')['submission_ref']=='S001'


@pytest.mark.parametrize('rpc_timeout,receipt_at',[(bridge.WAIT_SECONDS,500.),(7200,4100.)])
def test_first_rpc_receives_synchronous_result_with_declared_transport_guard(server,monkeypatch,rpc_timeout,receipt_at):
    clock=dict(now=100.);publications=[]
    publish=bridge._publish
    def tracked(path,data):
        publications.append(path);publish(path,data)
    def delayed_reply(path):
        if clock['now']<receipt_at:raise FileNotFoundError(path)
        request=c.read(server.directory/'submit.json')
        return bridge._encoded(dict(code=0,result=dict(status='known_success',call_id='call-A',
            handoff=dict(action='consume_terminal',reason='original_terminal_verified')),
            submission_ref=request['submission_ref'],request=request))
    monkeypatch.setattr(bridge,'_publish',tracked)
    monkeypatch.setattr(bridge,'_read_response',delayed_reply)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['now'])
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:clock.update(now=clock['now']+100.))
    response=bridge.client(server.directory,['run','--script','inert.py'],same_turn_wait=True,rpc_timeout=rpc_timeout)
    assert clock['now']==receipt_at and response['result']['status']=='known_success'
    assert response['result']['submission_ref']=='S001'
    assert publications==[server.directory/'submit.json']


def test_fixed_prefix_binds_rpc_timeout_before_scientific_argv(monkeypatch,tmp_path,capsys):
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline))
        return dict(code=0,result=dict(status='known_success',call_id='call-A',
            handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    assert bridge.main(['--submission-directory',str(tmp_path),'--same-turn-wait',
        '--rpc-timeout-seconds=7200','--','query','--call-id','call-A'])==0
    assert calls==[(['query','--call-id','call-A'],7300.)]
    assert json.loads(capsys.readouterr().out)['status']=='known_success'


@pytest.mark.parametrize('wall_remaining,expected_poll_deadline',[(None,7301.),(10.,105.)])
def test_declared_rpc_timeout_bounds_poll_and_yields_to_original_wall(
        monkeypatch,tmp_path,wall_remaining,expected_poll_deadline):
    from scidiscovery.research_loop import budget
    clock=dict(now=100.);calls=[]
    feedback=({} if wall_remaining is None else dict(review=dict(
        research_wall_deadline=dict(boot_id='boot-A',at_boottime=1000.+wall_remaining))))
    pending=dict(code=0,result=dict(status='running',call_id='call-A',feedback=feedback,
        handoff=dict(action='poll_original',same_turn_wait=True)))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',
        handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=2
        return pending if len(calls)==1 else terminal
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['now'])
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:clock.update(now=clock['now']+seconds))
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(boot_id='boot-A',at_boottime=900.+clock['now']))
    response=bridge.client(tmp_path,['query','--call-id','call-A'],rpc_timeout=7200)
    assert calls==[(['query','--call-id','call-A'],7300.),
        (['query','--call-id','call-A'],expected_poll_deadline)]
    assert response['result']['status']=='known_success'


def test_worker_argv_cannot_override_fixed_rpc_timeout(monkeypatch,tmp_path):
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline))
        return dict(code=2,result=dict(status='caller_error',accepted=False))
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    scientific=['query','--call-id','call-A','--rpc-timeout-seconds=9000']
    assert bridge.main(['--submission-directory',str(tmp_path),'--same-turn-wait',
        '--rpc-timeout-seconds=7200','--',*scientific])==2
    assert calls==[(scientific,7300.)]


@pytest.mark.parametrize('rpc_timeout',[0,-1,True,1.5,None])
def test_rpc_timeout_is_positive_integer_before_submission(monkeypatch,tmp_path,rpc_timeout):
    monkeypatch.setattr(bridge,'_client_rpc',forbidden)
    with pytest.raises(e.CallerError):
        bridge.client(tmp_path,['run','--script','inert.py'],rpc_timeout=rpc_timeout)


@pytest.mark.parametrize('wait_seconds,first_deadline',[(.25,100.25),(0.,105.)])
def test_client_explicit_positive_wait_cap_and_zero_receipt_budget(monkeypatch,tmp_path,wait_seconds,first_deadline):
    deadlines=[]
    def rpc(directory,arguments,*,deadline=None):
        deadlines.append(deadline)
        return dict(code=2,result=dict(status='running',call_id='call-A',
            handoff=dict(action='poll_original',same_turn_wait=True)))
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    bridge.client(tmp_path,['run','--script','inert.py'],allow_early_receipt=True, wait_seconds=wait_seconds)
    assert deadlines==[first_deadline]


@pytest.mark.parametrize('staged,scientific,expected_deadline',[
    (False,['query','--call-id','call-A'],100.+bridge.WAIT_SECONDS),
    (True,['query','--call-id','call-A'],100.+bridge.WAIT_SECONDS),
    (True,['query','--call-id','call-A','--wait-seconds','.25'],100.25),
    (True,['run','--script','probe.py','--timeout-seconds','1'],100.+bridge.WAIT_SECONDS),
    (True,['run','--script','probe.py','--timeout-seconds','30','--wait-seconds','.25'],100.25),
    (True,['note','--wait-seconds','0'],105.),
])
def test_staged_wait_marker_leaves_default_unsegmented_and_preserves_explicit_override(
        monkeypatch,tmp_path,capsys,staged,scientific,expected_deadline):
    requests=[]
    def rpc(directory,arguments,*,deadline=None):
        requests.append((arguments,deadline))
        return dict(code=3,result=dict(status='unknown'))
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    arguments=['--submission-directory',str(tmp_path)]+(['--same-turn-wait'] if staged else [])+['--allow-early-receipt','--']+scientific
    assert bridge.main(arguments)==3
    expected=scientific[:scientific.index('--wait-seconds')] if '--wait-seconds' in scientific else scientific
    assert requests==[(expected,expected_deadline)]
    result=json.loads(capsys.readouterr().out)
    assert ('handoff' in result) is (scientific[0]!='note')


@pytest.mark.parametrize('action,reason,staged,wait_seconds,expected_queries', [
    ('poll_original', 'host_wake_unavailable', True, None, 1),
    ('return_control', 'host_wait_authorized', True, 20.0, 1),
    ('poll_original', 'host_wake_unavailable', True, 0.0, 0),
    ('return_control', 'host_wait_authorized', False, 20.0, 0),
])
def test_task_marker_waits_on_confirmed_original_without_adapter_opt_in(
        monkeypatch,tmp_path,action,reason,staged,wait_seconds,expected_queries):
    calls=[]
    receipt=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
        handoff=dict(action=action,reason=reason,call_id='call-A')))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',submission_ref='S002',
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified',call_id='call-A')))
    collected=dict(code=0,result=dict(status='collected',state='known_success',call_id='call-A',
        submission_ref='S003',handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=3
        return [receipt,terminal,collected][len(calls)-1]
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    response=bridge.client(tmp_path,['run','--script','inert.py'],
        allow_early_receipt=True, wait_seconds=wait_seconds,same_turn_wait=staged)
    bound=100.+bridge.WAIT_SECONDS if wait_seconds is None else 100.+(
        bridge.CLIENT_RECEIPT_SECONDS if wait_seconds==0 else wait_seconds)
    poll_bound=100.+bridge.WAIT_SECONDS if wait_seconds is None else bound
    assert calls==[(['run','--script','inert.py'],bound)]+(
        [(['query','--call-id','call-A'],poll_bound),(['collect','--call-id','call-A'],poll_bound)]
        if expected_queries else [])
    if expected_queries:
        assert response['result']['status']=='collected'
        assert response['result']['call_id']=='call-A'
        assert response['result']['original_submission_ref']=='S001'
        assert response['result']['submission_ref']=='S003'
    else:
        assert response is receipt
        assert response['result']['handoff']==dict(action=action,reason=reason,call_id='call-A')


@pytest.mark.parametrize('action,reason',[
    ('poll_original','host_wake_unavailable'),
    ('return_control','host_wait_authorized'),
])
@pytest.mark.parametrize('early_opt_in',[False,True])
def test_default_wait_consumes_running_receipts_beyond_old_segments_until_terminal(
        monkeypatch,tmp_path,action,reason,early_opt_in):
    clock=dict(now=100.);calls=[];sleeps=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=4
        # Each legitimate receipt is within its own transport-silence bound;
        # the complete original call exceeds 180, 300 and 3600 seconds.
        clock['now']+=1300.
        terminal=len(calls)==4
        return dict(code=0,result=dict(status='known_success' if terminal else 'running',call_id='call-A',
            submission_ref=f'S{len(calls):03d}',handoff=dict(
                action='consume_terminal' if terminal else action,
                reason='original_terminal_verified' if terminal else reason,call_id='call-A')))
    def sleep(seconds):
        sleeps.append(seconds);clock['now']+=seconds
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['now'])
    monkeypatch.setattr(bridge.time,'sleep',sleep)
    response=bridge.client(tmp_path,['query','--call-id','call-A'],same_turn_wait=True,
        allow_early_receipt=early_opt_in)
    assert len(calls)==4 and calls[0][1]==100.+bridge.WAIT_SECONDS
    assert [arguments for arguments,_ in calls]==[['query','--call-id','call-A']]*4
    assert [deadline for _,deadline in calls[1:]]==[5001.,6302.5,7604.75]
    assert sleeps==[1.,1.5,2.25] and clock['now']>3700.
    assert response['result']['status']=='known_success'
    assert response['result']['submission_ref']=='S004'
    assert response['result']['original_submission_ref']=='S001'


@pytest.mark.parametrize('action,reason,enforced',[
    ('return_control','other_host_boundary',False),
    ('finalize_response','review_deadline_reached',False),
    ('reconcile_or_stop','original_state_or_query_unavailable',False),
    ('return_control','host_wait_authorized',True),
])
def test_task_marker_stops_on_changed_host_boundary_or_enforced_review(
        monkeypatch,tmp_path,action,reason,enforced):
    calls=[]
    pending=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
        handoff=dict(action='poll_original',reason='host_wake_unavailable')))
    boundary=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S002',
        feedback=dict(review=dict(requested=enforced,enforced=enforced)),
        handoff=dict(action=action,reason=reason)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);assert len(calls)<=2
        return pending if len(calls)==1 else boundary
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=20.,same_turn_wait=True)
    assert calls==[['query','--call-id','call-A'],['query','--call-id','call-A']]
    assert response['result']['handoff']==dict(action=action,reason=reason)
    assert response['result']['submission_ref']=='S002'
    assert response['result']['original_submission_ref']=='S001'


def test_resume_pending_exact_slot_returns_fresh_response_without_new_request(server,monkeypatch):
    request=dict(submission_ref='S001',arguments=['run','--script','inert.py'])
    bridge._publish(server.directory/'submit.json',bridge._encoded(request))
    fresh=dict(code=1,result=dict(status='known_failed',call_id='call-A',submission_ref='S001'))
    monkeypatch.setattr(bridge,'_await_response',lambda *args:fresh)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    response=bridge._client(server.directory,['resume','--submission-ref','S001'],deadline=110.)
    assert response is fresh
    assert c.read(server.directory/'submit.json')==request


def test_resume_absent_claim_is_caller_error(server):
    with pytest.raises(e.CallerError) as caught:
        bridge._recover_submission(server,['resume','--submission-ref','S999'])
    result=e.caller_feedback(caught.value)
    assert result['status']=='caller_error' and result['accepted'] is False
    assert result['error']=='submission_claim_missing'


@pytest.mark.parametrize('partial_state', ['pending', 'dispatched'])
def test_resume_partial_original_claim_remains_unknown(server, partial_state):
    # This Local claim has neither accepted evidence nor the admission locks
    # needed to prove non-publication, so a bound ID must remain unknown.
    server.configuration['execution_interface'] = dict(executor='local_execution:command')
    seed(server, known=False, arguments=['run', '--script', 'inert.py'])
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    if partial_state == 'dispatched':
        ledger.bind_call(1, 'S001', 'original-call')
    original_row = ledger.get(1, 'S001')
    response = bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    assert response['code'] == 2
    assert response['result']['status'] == 'unknown'
    assert response['result']['submission_ref'] == 'S001'
    if partial_state == 'dispatched':
        assert response['result']['call_id'] == 'original-call'
        assert response['result']['recovery'] == dict(submission_ref='S001', attempt=1,
            current_attempt_match=True, original_call_bound=False, same_turn_wait=False)
    else:
        assert 'recovery' not in response['result']
    assert ledger.get(1, 'S001') == original_row


def test_resume_changed_original_binding_remains_integrity_error(server):
    seed(server)
    tampered = bridge._encoded(dict(submission_ref='S002', arguments=['capabilities'])).decode('utf-8')
    conn = sqlite3.connect(str(server.ledger_path))
    try:
        with conn:
            conn.execute(
                'UPDATE submissions SET request_json = ?, request_sha256 = ? WHERE step = 1 AND submission_ref = ?',
                (tampered, submission_ledger.raw_sha256(tampered.encode('utf-8')), 'S001'),
            )
    finally:
        conn.close()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


@pytest.mark.parametrize('external,same_turn,current,query,task_wait', [
    (False, True, True, True, True),
    (True, True, False, True, True),
    (True, False, True, True, False),
    (True, False, True, True, True),
    (True, True, True, True, False),
    (True, True, True, False, True),
    (True, False, True, False, True),
])
def test_resume_polling_requires_verified_same_attempt_external_binding(
        server,monkeypatch,external,same_turn,current,query,task_wait):
    capabilities=(experiment_client.same_turn_wait_capability(),) if same_turn else ()
    body=dict(record_dir=str(server.root/'private/records'),scope=protocol.stage_scope(server.root,server.job),
        admission=dict(version=1,mode='hard'),max_seconds=10,
        native_attempt=dict(number=1,execution_key=server.identity))
    server.configuration=dict(body,execution_interface=dict(version=e.VERSION,
        executor='inert_receipt:experiment',config_record=body,terminal_evidence='adapter_result',
        capabilities=dict(query=query),public_capabilities=e._public_capabilities(
            SimpleNamespace(capabilities=lambda:capabilities))))
    source=server.work/'inert.py';source.write_text('pass\n')
    descriptor=LocalFileDescriptor(name='original-call',local_path=str(source),
        size_bytes=source.stat().st_size,media_type='text/x-python')
    records=e.Records(server.configuration)
    accepted=records.accept(descriptor,dict(parent=dict(candidate_id=None)),server.configuration['execution_interface'])
    call_id=accepted['call_id']
    if external:records.bind_external(call_id,'native-original','running')
    request=dict(submission_ref='S001',arguments=['run','--script',str(source)])
    raw=bridge._encoded(request)
    ledger=submission_ledger.SubmissionLedger(server.ledger_path)
    config_sha256=submission_ledger.canonical_sha256(server.configuration)
    created,_=ledger.reserve(1,'S001',attempt=1,command='run',request_bytes=raw,config_sha256=config_sha256)
    assert created
    stored_result=dict(status='submitted',call_id=call_id,
        handoff=dict(action='return_control',reason='host_wait_authorized',call_id=call_id))
    original_row=ledger.record_response(1,'S001',state='dispatched',response_code=2,
        response_json=submission_ledger._dumps_json(stored_result),call_id=call_id,
        result_ref=dict(kind='calls',calls=[bridge._call_evidence(server.configuration,call_id)]))
    if not current:server.client['attempt']=2
    receipt=bridge._recover_submission(server,['resume','--submission-ref','S001'])
    recovered=receipt['result']
    assert recovered['status']=='unknown'
    assert recovered['recovery']==dict(submission_ref='S001',attempt=1,current_attempt_match=current,
        original_call_bound=external,same_turn_wait=external and same_turn and current)
    queryable=external and current and query
    assert recovered['handoff']['action']==('poll_original' if queryable else 'reconcile_or_stop')
    assert (recovered['handoff'].get('same_turn_wait') is True)==(queryable and same_turn)
    calls=[]
    terminal=dict(code=0,result=dict(status='known_success',call_id=call_id,submission_ref='S002',
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified')))
    collected=dict(code=0,result=dict(status='collected',state='known_success',call_id=call_id,
        submission_ref='S003',handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);assert len(calls)<=3
        return [receipt,terminal,collected][len(calls)-1]
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    result=bridge.client(server.directory,['resume','--submission-ref','S001'],
        same_turn_wait=task_wait,allow_early_receipt=True, wait_seconds=20.)['result']
    polling=queryable and (task_wait or same_turn)
    assert calls==[['resume','--submission-ref','S001']]+([
        ['query','--call-id',call_id],['collect','--call-id',call_id]] if polling else [])
    if polling:
        assert result['status']=='collected'
        assert result['original_submission_ref']=='S001' and result['submission_ref']=='S003'
    assert ledger.get(1,'S001')==original_row
    assert not (server.root/'private/worker-submissions').exists()
    assert not (server.root/'host-runtime/worker-submissions').exists()
    assert records.external(call_id)==('native-original' if external else None)


@pytest.mark.parametrize('action',['reconcile_or_stop','return_control','finalize_response'])
def test_client_pending_state_does_not_override_host_action(monkeypatch,tmp_path,action):
    calls=[]
    response=dict(code=0,result=dict(status='running',call_id='call-A',
        handoff=dict(action=action,same_turn_wait=True)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);return response
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    assert bridge.client(tmp_path,['run','--script','inert.py'],allow_early_receipt=True, wait_seconds=10.) is response
    assert calls==[['run','--script','inert.py']]


@pytest.mark.parametrize('requested,enforced,expected_queries',[(True,True,0),(True,False,1),
    (None,False,1),(False,False,1)])
def test_client_honors_only_enforced_review_feedback(monkeypatch,tmp_path,requested,enforced,expected_queries):
    calls=[]
    pending=dict(code=0,result=dict(status='running',call_id='call-A',
        feedback=dict(review=dict(requested=requested,enforced=enforced),
            budget=dict(review_request=dict(requested=True,enforced=False))),
        handoff=dict(action='poll_original',same_turn_wait=True)))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',
        handoff=dict(action='consume_terminal',same_turn_wait=True)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);return pending if len(calls)==1 else terminal
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    bridge.client(tmp_path,['run','--script','inert.py'],allow_early_receipt=True, wait_seconds=10.)
    assert calls==[['run','--script','inert.py']]+([['query','--call-id','call-A']] if expected_queries else [])


def test_client_keeps_terminal_receipt_when_segment_cannot_collect(monkeypatch,tmp_path):
    calls=[]
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',submission_ref='S001',
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified',same_turn_wait=True)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);return terminal
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    assert bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=.1) is terminal
    assert calls==[['query','--call-id','call-A']]


def test_client_preserves_terminal_state_when_collection_receipt_is_unknown(monkeypatch,tmp_path):
    calls=[]
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',submission_ref='S001',
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified',same_turn_wait=True)))
    pending=dict(code=2,result=dict(status='unknown',submission_ref='S002'))
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);return terminal if len(calls)==1 else pending
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=10.)
    assert calls==[['query','--call-id','call-A'],['collect','--call-id','call-A']]
    assert response['result']['status']=='unknown'
    assert response['result']['call_id']=='call-A'
    assert response['result']['submission_ref']=='S002'
    assert response['result']['original_submission_ref']=='S001'
    assert response['result']['last_observed_terminal']==dict(call_id='call-A',state='known_success',submission_ref='S001')


@pytest.mark.parametrize('state,observed,bound,requested,enforced,action',[
    ('running',None,True,True,True,'finalize_response'),
    ('running',None,True,True,False,'poll_original'),
    ('running',None,True,None,False,'poll_original'),
    ('running',None,False,True,True,'reconcile_or_stop'),
    ('known_success',None,True,True,True,'reconcile_or_stop'),
    ('known_success',dict(status='known_success'),True,True,True,'consume_terminal'),
])
def test_handoff_enforced_review_stops_only_pending_polling(
        monkeypatch,state,observed,bound,requested,enforced,action):
    records=SimpleNamespace(accepted=lambda call_id:{},
        external=lambda call_id:'native-original' if bound else None)
    original=dict(execution_interface=dict(capabilities=dict(query=True)))
    monkeypatch.setattr(e,'Records',lambda config:records)
    monkeypatch.setattr(e,'original_configuration',lambda config,call_id:original)
    monkeypatch.setattr(e,'_retained_observation',lambda config,call_id:observed)
    monkeypatch.setattr(experiment_client,'supports_same_turn_wait',lambda interface:True)
    monkeypatch.setattr(experiment_client,'root_for_configuration',lambda config,**kwargs:None)
    result=dict(status=state,call_id='call-A',feedback=dict(
        review=dict(requested=requested,enforced=enforced,reason='review_deadline_reached'),
        budget=dict(review_request=dict(requested=True,enforced=False))))
    handoff=managed_wait.handoff({},result,'query')
    assert handoff['action']==action
    assert handoff['call_id']=='call-A'
    if action=='finalize_response':assert handoff['reason']=='review_deadline_reached'


@pytest.mark.parametrize('status,action',[
    ('research_note_recorded',None),('running',None),('running','return_control'),
    ('running','reconcile_or_stop'),('running','finalize_response'),
])
def test_resume_capability_alone_never_dispatches_query(monkeypatch,tmp_path,status,action):
    receipt=dict(code=0,result=dict(status=status,call_id='call-A',submission_ref='S001',
        recovery=dict(submission_ref='S001',current_attempt_match=True,
            original_call_bound=True,same_turn_wait=True),
        **(dict(handoff=dict(action=action,same_turn_wait=True)) if action else {})))
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);assert len(calls)==1
        return receipt
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    assert bridge.client(tmp_path,['resume','--submission-ref','S001'],allow_early_receipt=True, wait_seconds=20.) is receipt
    assert calls==[['resume','--submission-ref','S001']]


@pytest.mark.parametrize('current,bound,task_wait,reason',[
    (True,True,True,'host_wait_authorized'),(False,True,True,'host_wait_authorized'),
    (True,False,True,'host_wait_authorized'),(True,True,False,'host_wait_authorized'),
    (True,True,True,'other_host_boundary')])
def test_resume_unknown_host_wait_requires_verified_binding_and_task_marker(
        monkeypatch,tmp_path,current,bound,task_wait,reason):
    receipt=dict(code=0,result=dict(status='unknown',call_id='call-A',submission_ref='S010',
        recovery=dict(submission_ref='S001',current_attempt_match=current,original_call_bound=bound),
        handoff=dict(action='return_control',reason=reason)))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',submission_ref='S011',
        handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);assert len(calls)<=2
        return receipt if len(calls)==1 else terminal
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    response=bridge.client(tmp_path,['resume','--submission-ref','S001'],
        same_turn_wait=task_wait,allow_early_receipt=True, wait_seconds=20.)
    poll=current and bound and task_wait and reason=='host_wait_authorized'
    assert calls==[['resume','--submission-ref','S001']]+([['query','--call-id','call-A']] if poll else [])
    if poll:assert response['result']['original_submission_ref']=='S001'


@pytest.mark.parametrize('terminal,blocking',[(False,None),(False,'S009'),(True,None),(True,'S009')])
def test_automatic_rpc_contention_preserves_previous_exact_receipt(monkeypatch,tmp_path,terminal,blocking):
    receipt=dict(code=0,result=dict(status='known_success' if terminal else 'running',
        call_id='call-A',submission_ref='S001',
        handoff=dict(action='reconcile_or_stop' if terminal else 'poll_original',
            reason='original_terminal_unverified' if terminal else 'same_turn_wait',same_turn_wait=True)))
    expected=json.loads(json.dumps(receipt));calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments)
        if len(calls)==1:return receipt
        raise bridge._SubmissionSlotBusy('An original request owns the slot',
            error='submission_lock_busy' if blocking is None else 'submission_slot_pending',
            blocking_submission_ref=blocking)
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=20.)
    expected['result']['polling_blocked']=dict(reason='submission_lock_busy' if blocking is None else 'submission_slot_pending')
    if blocking is not None:expected['result']['blocking_submission_ref']=blocking
    assert response==expected
    assert receipt['result']['submission_ref']=='S001'
    assert calls==[['query','--call-id','call-A'],['collect' if terminal else 'query','--call-id','call-A']]


def test_automatic_rpc_integrity_failure_is_not_transient_contention(monkeypatch,tmp_path):
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments)
        if len(calls)>1:raise ValueError('Scientific submission slot was replaced')
        return dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
            handoff=dict(action='poll_original',same_turn_wait=True)))
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    with pytest.raises(ValueError,match='slot was replaced'):
        bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=20.)


def test_new_unpublished_request_never_inherits_previous_submission_reference(server,monkeypatch):
    seed(server)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    response=bridge._client(server.directory,['query','--call-id','call-new'],deadline=99.)
    assert 'submission_ref' not in response['result'] and 'call_id' not in response['result']
    assert response['result']['handoff']['reason']=='submission_not_published'
    assert c.read(server.directory/'submit.json')['submission_ref']=='S001'


@pytest.mark.parametrize('arguments',[['resume'],['resume','--submission-ref','invalid'],
    ['resume','--submission-ref'],['resume','--other','S001']])
def test_client_bad_or_unaddressed_resume_is_caller_error(server,arguments):
    with pytest.raises(e.CallerError):bridge._client(server.directory,arguments,deadline=100.)
    assert not (server.directory/'submit.json').exists()


def test_pending_other_request_is_typed_prepublication_contention(server,monkeypatch):
    request=dict(submission_ref='S009',arguments=['query','--call-id','call-B'])
    bridge._publish(server.directory/'submit.json',bridge._encoded(request))
    with pytest.raises(bridge._SubmissionSlotBusy) as caught:
        bridge._client(server.directory,['query','--call-id','call-A'],deadline=100.)
    assert caught.value.blocking_submission_ref=='S009'
    assert c.read(server.directory/'submit.json')==request


def test_partial_recovery_has_specific_handoff_reason(server):
    seed(server,known=False)
    result=bridge._recover_submission(server,['resume','--submission-ref','S001'])['result']
    assert result['handoff']['reason']=='original_submission_incomplete'
    pending=bridge._pending_cache(dict(result=dict(call_id='call-A')),[])
    assert pending['result']['handoff']['reason']=='original_receipt_requires_reconciliation'


@pytest.mark.parametrize('remaining',[0.,-3.,5.,5.5])
def test_helper_wall_closeout_preserves_receipt_without_sleep_or_rpc(monkeypatch,tmp_path,remaining):
    from scidiscovery.research_loop import budget
    receipt=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
        feedback=dict(review=dict(requested=False,enforced=False,
            research_wall_deadline=dict(boot_id='boot-A',at_boottime=1000.+remaining))),
        handoff=dict(action='poll_original',same_turn_wait=True)))
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)==1
        return receipt
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',forbidden)
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(boot_id='boot-A',at_boottime=1000.))
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=300.)
    assert response['result']['handoff']['action']=='finalize_response'
    assert response['result']['handoff']['reason']=='research_wall_deadline_reached'
    assert {key:response['result'][key] for key in ('status','call_id','submission_ref')}==dict(
        status='running',call_id='call-A',submission_ref='S001')
    assert calls==[(['query','--call-id','call-A'],400.)]


@pytest.mark.parametrize('suspend',[False,True])
def test_helper_resamples_boot_clock_after_sleep_and_clips_subsequent_rpc(monkeypatch,tmp_path,suspend):
    from scidiscovery.research_loop import budget
    clock=dict(monotonic=100.,boottime=1000.)
    receipt=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
        feedback=dict(review=dict(research_wall_deadline=dict(boot_id='boot-A',at_boottime=1010.))),
        handoff=dict(action='poll_original',same_turn_wait=True)))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',
        handoff=dict(action='consume_terminal',same_turn_wait=True)))
    calls=[];sleeps=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=2
        return receipt if len(calls)==1 else terminal
    def sleep(seconds):
        sleeps.append(seconds);clock['monotonic']+=seconds
        clock['boottime']+=9. if suspend else seconds
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['monotonic'])
    monkeypatch.setattr(bridge.time,'sleep',sleep)
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(boot_id='boot-A',at_boottime=clock['boottime']))
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=300.)
    assert sleeps==[1.]
    if suspend:
        assert len(calls)==1 and response['result']['handoff']['action']=='finalize_response'
    else:
        assert calls==[(['query','--call-id','call-A'],400.),(['query','--call-id','call-A'],105.)]
        assert response['result']['status']=='known_success'


@pytest.mark.parametrize('wall',[
    None,dict(boot_id='other-boot',at_boottime=1001.),
    dict(boot_id='boot-A',at_boottime=-1.),dict(boot_id='boot-A',at_boottime=float('nan')),
    dict(boot_id='boot-A',at_boottime=True),dict(at_boottime=1001.),
])
def test_helper_ignores_absent_invalid_or_wrong_boot_wall_and_soft_budget_advice(monkeypatch,tmp_path,wall):
    from scidiscovery.research_loop import budget
    calls=[]
    pending=dict(code=0,result=dict(status='running',call_id='call-A',
        feedback=dict(review=dict(requested=True,enforced=False,deadline_boottime=1.,
                research_wall_deadline=wall),
            budget=dict(reserve_state='exhausted',seconds_remaining=0,
                review_request=dict(requested=True,enforced=False))),
        handoff=dict(action='poll_original',same_turn_wait=True)))
    terminal=dict(code=0,result=dict(status='known_success',call_id='call-A',
        handoff=dict(action='consume_terminal',same_turn_wait=True)))
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=2
        return pending if len(calls)==1 else terminal
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(boot_id='boot-A',at_boottime=1000.))
    assert bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=20.)['result']['status']=='known_success'
    assert calls==[(['query','--call-id','call-A'],120.),(['query','--call-id','call-A'],120.)]


def test_helper_main_consumes_host_wall_identity_without_printing_it(monkeypatch,tmp_path,capsys):
    receipt=dict(code=0,result=dict(status='running',call_id='call-A',feedback=dict(
        review=dict(requested=False,enforced=False,reason=None,
            research_wall_deadline=dict(boot_id='host-private-boot',at_boottime=1001.)),
        budget=dict(seconds_remaining=12.))))
    monkeypatch.setattr(bridge,'client',lambda *args,**kwargs:receipt)
    assert bridge.main(['--submission-directory',str(tmp_path),'query','--call-id','call-A'])==0
    result=json.loads(capsys.readouterr().out)
    assert result['feedback']==dict(review=dict(requested=False,enforced=False,reason=None),
        budget=dict(seconds_remaining=12.))
    assert 'research_wall_deadline' in receipt['result']['feedback']['review']


@pytest.mark.parametrize('terminal',[False,True])
def test_wall_clipped_rpc_keeps_prior_receipt_and_separate_outstanding_submission(monkeypatch,tmp_path,terminal):
    from scidiscovery.research_loop import budget
    clock=dict(monotonic=100.,boottime=1000.)
    receipt=dict(code=0,result=dict(status='known_success' if terminal else 'running',
        call_id='call-A',submission_ref='S001',
        feedback=dict(review=dict(research_wall_deadline=dict(boot_id='boot-A',at_boottime=1010.))),
        handoff=dict(action='reconcile_or_stop' if terminal else 'poll_original',
            reason='original_terminal_unverified' if terminal else 'same_turn_wait',same_turn_wait=True)))
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline))
        if len(calls)==1:return receipt
        clock.update(monotonic=105.,boottime=1005.)
        response=bridge._unknown(reason='original_submission_response_pending')
        response['result']['submission_ref']='S002'
        return response
    def sleep(seconds):
        clock['monotonic']+=seconds;clock['boottime']+=seconds
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['monotonic'])
    monkeypatch.setattr(bridge.time,'sleep',sleep)
    monkeypatch.setattr(budget,'clock_stamp',lambda:dict(boot_id='boot-A',at_boottime=clock['boottime']))
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=300.)
    assert len(calls)==2 and calls[1][1]==105.
    assert response['result']['handoff']['action']=='finalize_response'
    assert response['result']['submission_ref']=='S001'
    assert response['result']['call_id']=='call-A'
    assert response['result']['status']==('known_success' if terminal else 'running')
    assert response['result']['blocking_submission_ref']=='S002'


def test_client_lock_timeout_is_typed_prepublication_contention(server,monkeypatch):
    def locked(*args):raise BlockingIOError('inert lock contention')
    monkeypatch.setattr(bridge.fcntl,'flock',locked)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    with pytest.raises(bridge._SubmissionSlotBusy) as caught:
        bridge._client_rpc(server.directory,['query','--call-id','call-A'],deadline=99.)
    assert caught.value.error=='submission_lock_busy'
    assert caught.value.blocking_submission_ref is None
    assert not (server.directory/'submit.json').exists()


def test_helper_bad_resume_prints_structured_caller_error(server,capsys):
    assert bridge.main(['--submission-directory',str(server.directory),'resume'])==2
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='caller_error' and result['accepted'] is False
    assert result['handoff']['action']=='correct_request'


def test_followup_query_pending_receipt_retains_exact_known_call_and_both_references(monkeypatch,tmp_path):
    pending=dict(code=0,result=dict(status='running',call_id='call-A',submission_ref='S001',
        handoff=dict(action='poll_original',same_turn_wait=True)))
    outstanding=bridge._unknown(reason='original_submission_response_pending')
    outstanding['result']['submission_ref']='S002'
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments);assert len(calls)<=2
        return pending if len(calls)==1 else outstanding
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:100.)
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:None)
    response=bridge.client(tmp_path,['query','--call-id','call-A'],allow_early_receipt=True, wait_seconds=20.)
    assert calls==[['query','--call-id','call-A'],['query','--call-id','call-A']]
    assert response['result']['status']=='unknown'
    assert response['result']['call_id']=='call-A'
    assert response['result']['submission_ref']=='S002'
    assert response['result']['original_submission_ref']=='S001'


def display_receipt(tmp_path,*,status='collected',action='consume_terminal'):
    work=tmp_path/'task';directory=work/'work/experiment';directory.mkdir(parents=True)
    output_dir=work/'work/retained-experiments/call-A/outputs';output_dir.mkdir(parents=True)
    outputs=[]
    for name,text in [('result.json','{"metrics":{"score":0.8},"detail":"'+'r'*1100+'"}'),
            ('execution-logs/stderr.txt','retained warning\n'),('execution-logs/stdout.txt','completed\n')]:
        path=output_dir/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
        outputs.append(dict(name=name,path=str(path),size_bytes=len(text.encode()),
            media_type='application/json' if name.endswith('.json') else 'text/plain',retention='retained_original'))
    facts=dict(version=1,scope=dict(kind='single_call',node='current'),coverage='accepted_scope',
        observed_calls=1,additional_calls=0,omitted_rows=0,calls=[dict(call_id='call-A',status='known_success',
            native_state='succeeded',scientific_result='available',selected_code=dict(commit='a'*40),
            navigation=dict(result=['work/retained-experiments/call-A/outputs/result.json']))])
    response=dict(code=0,result=dict(status=status,call_id='call-A',submission_ref='S001',outputs=outputs,
        execution_facts=facts,adapter_report_interpretation='duplicate',research_note_hint='duplicate',
        engineering_check=dict(status='not_run',note='original_call_has_no_bound_engineering_check'),
        handoff=dict(action=action,reason='original_terminal_verified',same_turn_wait=True,instruction='long original instruction')))
    return directory,response


def test_worker_stdout_compacts_validated_retained_receipt_without_mutating_host_bytes(tmp_path):
    directory,response=display_receipt(tmp_path)
    request=dict(submission_ref='S001',arguments=['collect','--call-id','call-A'])
    original=bridge._encoded(request);bridge._publish(directory/'submit.json',original)
    host=dict(response,request=request,submission_ref='S001')
    host_bytes=bridge._encoded(host);bridge._publish(directory/'response.json',host_bytes)
    accepted=bridge._await_response(directory,request,original,bridge.time.monotonic()+1)
    before=json.loads(json.dumps(accepted))
    shown=bridge._stdout_result(accepted,directory)
    assert shown['output_dir']=='work/retained-experiments/call-A/outputs'
    assert shown['outputs']==[dict(name=item['name'],size_bytes=item['size_bytes']) for item in response['result']['outputs']]
    assert shown['state']=='known_success' and shown['native_state']=='succeeded'
    assert shown['code_commit']=='a'*40
    assert 'execution_facts' not in shown and 'engineering_check' not in shown
    assert 'research_note_hint' not in shown and 'adapter_report_interpretation' not in shown
    assert shown['submission_ref']=='S001' and shown['handoff']['action']=='consume_terminal'
    assert len(shown['output_preview'][0]['text'])>=900
    assert any('retained warning' in item['text'] for item in shown['output_preview'])
    assert len(bridge._encoded(shown))<2500
    assert str(tmp_path) not in json.dumps(shown)
    assert accepted==before and (directory/'response.json').read_bytes()==host_bytes


@pytest.mark.parametrize('status',['known_success','known_failed',None])
def test_fast_verified_stdout_keeps_original_status_and_compacts_complete_navigation(tmp_path,status):
    directory,response=display_receipt(tmp_path,status=status)
    result=response['result'];row=result['execution_facts']['calls'][0]
    terminal='known_failed' if status=='known_failed' else 'known_success'
    row.update(status=terminal,scientific_result='missing',observation_basis='accepted_terminal',
        native_attempt=2,native_state='failed' if terminal=='known_failed' else 'succeeded')
    row['selected_code']['entry']='code/original.py'
    if status is None:
        result.pop('status');result['state']='succeeded'
    original=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    assert shown.get('status')==status
    assert shown['state']==('succeeded' if status is None else terminal)
    assert shown['native_attempt']==2 and shown['observation_basis']=='accepted_terminal'
    assert shown['scientific_result_status']=='missing' and shown['code_entry']=='code/original.py'
    assert shown['output_dir']=='work/retained-experiments/call-A/outputs'
    assert shown['output_preview'] and 'execution_facts' not in shown
    assert shown['handoff']['action']=='consume_terminal' and response==original


@pytest.mark.parametrize('case',['no_outputs','empty_outputs','missing_preview','binary_preview'])
def test_verified_terminal_instruction_names_only_available_navigation(tmp_path,case):
    directory,response=display_receipt(tmp_path,status='known_success')
    result=response['result'];row=result['execution_facts']['calls'][0]
    if case in {'no_outputs','empty_outputs'}:
        result.pop('outputs');row['navigation']={}
        if case=='empty_outputs':result['outputs']=[]
    else:
        for item in result['outputs']:
            path=Path(item['path'])
            if case=='missing_preview':path.unlink()
            else:path.write_bytes(b'\0'*item['size_bytes'])
    original=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    instruction=shown['handoff']['instruction']
    assert 'output_preview' not in shown and 'output_preview' not in instruction
    assert ('output_dir' in instruction)==('output_dir' in shown)
    assert ('output_dir' in shown)==(case in {'missing_preview','binary_preview'})
    assert shown['status']=='known_success' and response==original


@pytest.mark.parametrize('change',['foreign_workspace','legacy_public_run','relative_path','traversal_name','invalid_call','unexpected_field'])
def test_worker_stdout_never_invents_retained_alias_for_unsupported_layout(tmp_path,change):
    directory,response=display_receipt(tmp_path)
    result=response['result'];output=result['outputs'][0]
    if change=='foreign_workspace':output['path']=str(tmp_path/'other'/output['name'])
    elif change=='legacy_public_run':output['path']=str(tmp_path/'runs/model_run1.pkl')
    elif change=='relative_path':output['path']='work/retained-experiments/call-A/outputs/result.json'
    elif change=='traversal_name':output['name']='../result.json'
    elif change=='invalid_call':result['call_id']='../call-A'
    else:output['new_receipt_field']='preserve me'
    before=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    assert shown['outputs']==result['outputs']
    assert 'output_dir' not in shown and 'output_preview' not in shown
    assert response==before


@pytest.mark.parametrize('unsafe',['file_link','directory_link','fifo','missing','size_mismatch','binary','parent'])
def test_bounded_public_preview_refuses_unsafe_or_unusable_paths(tmp_path,unsafe):
    public=tmp_path/'public';public.mkdir();target=public/'log.txt';text=b'public log\n'
    target.write_bytes(text);relative='public/log.txt';size=len(text)
    if unsafe=='file_link':
        target.unlink();target.symlink_to(tmp_path/'other.txt');(tmp_path/'other.txt').write_bytes(text)
    elif unsafe=='directory_link':
        target.unlink();public.rmdir();(tmp_path/'other').mkdir();(tmp_path/'other/log.txt').write_bytes(text)
        public.symlink_to(tmp_path/'other',target_is_directory=True)
    elif unsafe=='fifo':target.unlink();os.mkfifo(target)
    elif unsafe=='missing':target.unlink()
    elif unsafe=='size_mismatch':size+=1
    elif unsafe=='binary':target.write_bytes(b'\x00'*size)
    else:relative='../public/log.txt'
    assert bridge._read_preview(tmp_path,relative,size,100) is None


def test_public_preview_bounds_large_malformed_logs_and_retains_fallback_path(tmp_path):
    directory,response=display_receipt(tmp_path)
    item=response['result']['outputs'][0];path=directory.parent.parent/'work/retained-experiments/call-A/outputs/result.json'
    path.write_bytes(b'{malformed '+b'x'*100_000);item['size_bytes']=path.stat().st_size
    shown=bridge._stdout_result(response,directory)
    preview=shown['output_preview'][0]
    assert preview['name']=='result.json'
    assert preview['text'].startswith('{malformed ') and preview['truncated'] is True
    assert len(bridge._encoded(shown))<2500
    assert path.stat().st_size==100_011


@pytest.mark.parametrize('failed',[False,True])
def test_large_result_reserves_serialized_space_for_both_log_tails(tmp_path,failed):
    directory,response=display_receipt(tmp_path)
    if failed:
        response['result']['execution_facts']['calls'][0].update(
            status='known_failed',native_state='failed',returncode=7)
    diagnostic='Exception context from the original captured call\n'+'e'*920+'\nFINAL STDERR\n'
    texts=['{"metrics":{"score":0.8},"detail":"'+'r'*9000+'"}',
        '\\"研究'*3000+'\n'+diagnostic,'\\"研究'*3000+'\nFINAL STDOUT\n']
    originals={}
    for item,text in zip(response['result']['outputs'],texts):
        path=Path(item['path']);path.write_text(text);item['size_bytes']=len(text.encode())
        originals[path]=path.read_bytes()
    before=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    previews={item['name']:item for item in shown['output_preview']}
    assert set(previews)=={'result.json','execution-logs/stderr.txt','execution-logs/stdout.txt'}
    assert previews['result.json']['text'].startswith('{"metrics":{"score":0.8}')
    assert previews['execution-logs/stderr.txt']['text'].endswith('FINAL STDERR\n')
    assert previews['execution-logs/stdout.txt']['text'].endswith('FINAL STDOUT\n')
    assert shown['output_preview'][0]['name']==('execution-logs/stderr.txt' if failed else 'result.json')
    bound=bridge.FAILED_OUTPUT_PREVIEW_BYTES if failed else bridge.OUTPUT_PREVIEW_BYTES
    assert len(bridge._encoded(shown['output_preview']))<=bound
    if failed:assert previews['execution-logs/stderr.txt']['text'].endswith(diagnostic)
    assert response==before and all(path.read_bytes()==raw for path,raw in originals.items())


@pytest.mark.parametrize('extra',[{},dict(binding='accepted-original'),dict(public_error=dict(code='unsupported'))])
def test_stdout_suppresses_only_exact_optional_unbound_unsupported_engineering(tmp_path,extra):
    directory,response=display_receipt(tmp_path)
    check=dict(status='unsupported',note='optional_isolated_replay_not_declared',**extra)
    response['result']['engineering_check']=check
    shown=bridge._stdout_result(response,directory)
    assert ('engineering_check' not in shown)==(not extra)
    assert response['result']['engineering_check']==check


@pytest.mark.parametrize('evidence',[None,'unknown','diagnostic','validation'])
def test_stdout_keeps_omitted_only_fact_envelope_with_unrecoverable_evidence(tmp_path,evidence):
    directory,response=display_receipt(tmp_path)
    facts=response['result']['execution_facts']
    facts.update(calls=[],omitted_rows=1,status_counts=dict(known_success=1,unknown=0))
    if evidence=='unknown':facts['status_counts']=dict(known_success=0,unknown=1)
    elif evidence=='diagnostic':facts['diagnostic']=dict(code='original_result_invalid')
    elif evidence=='validation':facts['validation_error']='Original metric schema mismatch'
    shown=bridge._stdout_result(response,directory)
    assert shown['execution_facts']==facts


@pytest.mark.parametrize('conflict',['counts','code_entry','validity','extra_fact'])
def test_stdout_keeps_fact_view_when_machine_evidence_cannot_be_deduplicated(tmp_path,conflict):
    directory,response=display_receipt(tmp_path)
    result=response['result'];facts=result['execution_facts'];row=facts['calls'][0]
    if conflict=='counts':facts['status_counts']=dict(known_success=0,unknown=1)
    elif conflict=='code_entry':
        row['selected_code']['entry']='code/original.py';result['code_entry']='code/other.py'
    elif conflict=='validity':
        row['scientific_result']='invalid';result['scientific_result_status']='missing'
    else:facts['validation_error']='Original metric schema mismatch'
    shown=bridge._stdout_result(response,directory)
    assert shown['execution_facts']==facts


def test_fat_single_call_navigation_deduplicates_after_producer_preserves_failure(tmp_path):
    from scidiscovery.research_loop import execution_facts
    directory,response=display_receipt(tmp_path)
    result=response['result'];prefix='work/retained-experiments/call-A/outputs'
    output_root=Path(result['outputs'][0]['path']).parent
    for index in range(27):
        name=f'artifact-{index:02d}-'+'x'*140+'.npz'
        result['outputs'].append(dict(name=name,path=str(output_root/name),size_bytes=1024,
            media_type='application/octet-stream',retention='retained_original'))
    error=dict(code='solver_failed',diagnostic='Original scientific result is invalid',returncode=7)
    fact=dict(call_id='call-A',status='known_failed',observation_basis='accepted_terminal',
        scientific_result='invalid',native_attempt=2,native_state='failed',
        selected_code=dict(commit='a'*40,entry='code/original.py'),public_error=error)
    result['execution_facts']=execution_facts.render(facts=[fact],
        scope=dict(kind='single_call',node='current'),coverage='accepted_scope',
        public_refs={'call-A':dict(result=[prefix+'/'+item['name'] for item in result['outputs']])})
    count=result['execution_facts']['calls'][0]['navigation_omitted_count']
    original=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    assert 'execution_facts' not in shown
    assert shown['state']=='known_failed' and shown['public_error']==error and shown['returncode']==7
    assert shown['native_attempt']==2 and shown['observation_basis']=='accepted_terminal'
    assert shown['scientific_result_status']=='invalid' and shown['code_entry']=='code/original.py'
    assert shown['output_navigation_omitted_count']==count
    assert response==original


def test_public_preview_can_read_bounded_tail_without_changing_original(tmp_path):
    data=b'old prefix\n'+b'x'*10_000+b'final diagnostic\n';path=tmp_path/'log.txt';path.write_bytes(data)
    observed=bridge._read_preview(tmp_path,'log.txt',len(data),64,tail=True)
    assert observed is not None and observed[0].endswith('final diagnostic\n') and observed[1] is True
    assert len(observed[0].encode())==64 and path.read_bytes()==data


def test_worker_stdout_does_not_preview_pending_or_exceptional_handoffs(tmp_path):
    directory,response=display_receipt(tmp_path,action='reconcile_or_stop')
    response['result']['handoff'].update(reason='original_terminal_unverified',instruction='Keep exact exceptional instruction')
    shown=bridge._stdout_result(response,directory)
    assert 'output_preview' not in shown
    assert shown['handoff']==response['result']['handoff']
    assert 'execution_facts' in shown


def test_worker_stdout_preserves_failure_diagnostics_when_deduplicating_facts(tmp_path):
    directory,response=display_receipt(tmp_path)
    row=response['result']['execution_facts']['calls'][0]
    row.update(status='known_failed',native_state='failed',scientific_result='invalid',
        public_error=dict(code='solver_failed',diagnostic='Exact useful failure',returncode=7))
    response['result'].update(diagnostic=dict(path='work/experiment/diagnostics/D1.json'),
        engineering_check=dict(status='unknown',note='accepted_engineering_check_has_no_verified_outcome'))
    shown=bridge._stdout_result(response,directory)
    assert shown['state']=='known_failed' and shown['native_state']=='failed' and shown['returncode']==7
    assert shown['public_error']==row['public_error'] and shown['scientific_result_status']=='invalid'
    assert shown['diagnostic']==response['result']['diagnostic']
    assert shown['engineering_check']==response['result']['engineering_check']


@pytest.mark.parametrize('status',['research_note_recorded','caller_error','unknown'])
def test_worker_stdout_removes_note_interpretation_only_from_acknowledgement(tmp_path,status):
    response=dict(code=0,result=dict(status=status,interpretation='preserve except note ack',
        note='authored note or diagnostic',diagnostic=dict(path='work/experiment/diagnostics/D1.json')))
    shown=bridge._stdout_result(response,tmp_path)
    assert ('interpretation' in shown)==(status!='research_note_recorded')
    assert shown['note']==response['result']['note'] and shown['diagnostic']==response['result']['diagnostic']


def ordinary_display_feedback():
    return dict(version=1,qualification='duplicate',review=dict(requested=False,enforced=False,reason=None,
        inflight_usage_unknown=True,research_wall_deadline=dict(boot_id='boot-A',at_boottime=1100.)),
        budget=dict(status='observed_advice',observed_at=1.,inflight_usage_unknown=True,
            target_state='within',reserve_state='within',review_request=dict(requested=False,reason=None,enforced=False),
            notification_channel=dict(status='unavailable',reason='not_preflighted')))


def applied_display_wall():
    return dict(wall=dict(call_id='call-A',
        research_wall_deadline=dict(boot_id='boot-A',at_boottime=1100.)))


@pytest.mark.parametrize('adapter_wait,case', [
    (False, 'polled_running'),
    (False, 'polled_terminal'),
    (False, 'initial_terminal'),
    (False, 'zero'),
    (False, 'abort'),
    (False, 'wrong_boot'),
    (False, 'unknown'),
    (False, 'changed_cutoff'),
    (False, 'finalize'),
    (True, 'polled_running'),
    (True, 'abort'),
])
def test_main_folds_feedback_for_terminal_or_applied_exact_in_loop_wall(
        monkeypatch,tmp_path,capsys,adapter_wait,case):
    from scidiscovery.research_loop import budget
    clock=dict(now=100.);calls=[];stamps=[]
    def receipt():
        return dict(code=0,result=dict(status='running',call_id='call-A',feedback=ordinary_display_feedback(),
            handoff=(dict(action='poll_original',reason='same_turn_wait',same_turn_wait=True)
                if adapter_wait else dict(action='return_control',reason='host_wait_authorized'))))
    initial=receipt();following=receipt()
    if case=='initial_terminal':
        initial['result'].update(status='known_success')
        initial['result']['handoff'].update(action='consume_terminal',reason='original_terminal_verified')
    elif case=='abort':initial['result']['feedback']['review'].update(requested=True,enforced=True,reason='review_deadline_reached')
    elif case=='polled_terminal':
        following['result'].update(status='collected',state='known_success')
        following['result']['handoff'].update(action='consume_terminal',reason='original_terminal_verified')
    elif case=='unknown':following['result']['status']='unknown'
    elif case=='changed_cutoff':following['result']['feedback']['review']['research_wall_deadline']['at_boottime']=1101.
    elif case=='finalize':following['result']['handoff'].update(action='finalize_response',reason='research_wall_deadline_reached')
    def rpc(directory,arguments,*,deadline=None):
        calls.append((arguments,deadline));assert len(calls)<=2
        if len(calls)==2:clock['now']=118.
        return initial if len(calls)==1 else following
    def stamp():
        stamps.append(True)
        return dict(boot_id='other-boot' if case=='wrong_boot' else 'boot-A',at_boottime=1000.)
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    monkeypatch.setattr(bridge.time,'monotonic',lambda:clock['now'])
    monkeypatch.setattr(bridge.time,'sleep',lambda seconds:clock.update(now=clock['now']+seconds))
    monkeypatch.setattr(budget,'clock_stamp',stamp)
    assert bridge.main(['--submission-directory',str(tmp_path),'--same-turn-wait',
        '--allow-early-receipt','--','query','--call-id','call-A',
        '--wait-seconds','0' if case=='zero' else '20'])==0
    shown=json.loads(capsys.readouterr().out)
    assert ('feedback' not in shown)==(case in {'polled_running','polled_terminal','initial_terminal','unknown','finalize'})
    assert len(calls)==(1 if case in {'initial_terminal','zero','abort'} else 2)
    if case in {'initial_terminal','zero','abort'}:assert not stamps
    else:assert stamps
    assert 'research_wall_deadline' not in shown.get('feedback',{}).get('review',{})


@pytest.mark.parametrize('status,case',[
    ('collected','ordinary'),('collected','failed'),
    *[('known_success',case) for case in ['ordinary','no_wall','canonical_review','requested','enforced_review',
    'unknown_review','notice','unknown_field','error','diagnostic','related_diagnostics','public_error',
    'returncode','failed','unknown','status_conflict','wrong_call','wrong_action','wrong_reason','invalid_result']],
])
def test_initial_terminal_folds_neutral_feedback_independently_of_diagnostics(monkeypatch,tmp_path,status,case):
    from scidiscovery.research_loop import budget

    feedback=ordinary_display_feedback()
    result=dict(status=status,state='known_success',call_id='call-A',feedback=feedback,
        handoff=dict(action='consume_terminal',reason='original_terminal_verified'))
    response=dict(code=0,result=result)
    if case=='no_wall':feedback['review'].pop('research_wall_deadline')
    elif case=='canonical_review':feedback['review']['enforced']=True
    elif case=='requested':feedback['review'].update(requested=True,enforced=False,reason='review_requested')
    elif case=='enforced_review':feedback['review'].update(requested=True,enforced=True,reason='review_deadline_reached')
    elif case=='unknown_review':feedback['review']['enforced']=None
    elif case=='notice':feedback['budget']['closeout_notices']=dict(shared=dict(text='Retain warning'))
    elif case=='unknown_field':feedback['review']['new_field']='Retain unknown advice'
    elif case=='error':response['code']=2
    elif case=='diagnostic':result['diagnostic']=dict(path='work/experiment/diagnostics/D1.json')
    elif case=='related_diagnostics':result['related_diagnostics']=[dict(path='work/experiment/diagnostics/D1.json')]
    elif case=='public_error':result['public_error']=dict(code='solver_failed',diagnostic='Retain original error')
    elif case=='returncode':result['returncode']=7
    elif case=='failed':result['state']='known_failed'
    elif case=='unknown':result['state']='unknown'
    elif case=='status_conflict':result['status']='running'
    elif case=='wrong_call':result['handoff']['call_id']='call-B'
    elif case=='wrong_action':result['handoff']['action']='reconcile_or_stop'
    elif case=='wrong_reason':result['handoff']['reason']='original_terminal_unverified'
    elif case=='invalid_result':result['scientific_result_status']='invalid'
    original=json.loads(json.dumps(response))
    monkeypatch.setattr(budget,'clock_stamp',forbidden)
    shown=bridge._stdout_result(response,tmp_path)
    neutral=case in {'ordinary','no_wall','error','diagnostic','related_diagnostics','public_error','returncode','invalid_result'}
    assert ('feedback' not in shown)==(neutral or case=='failed' and status=='collected')
    for key in ('diagnostic','related_diagnostics','public_error','scientific_result_status'):
        if key in result:assert shown[key]==result[key]
    assert response==original


@pytest.mark.parametrize('case',['ordinary','no_wall','wrong_boot','requested','unknown_review','notice','unknown_field',
    'no_fact','wrong_call','wrong_cutoff','unknown','error','finalize'])
def test_worker_stdout_folds_only_neutral_feedback_after_any_cutoff_is_consumed(monkeypatch,tmp_path,case):
    from scidiscovery.research_loop import budget
    feedback=ordinary_display_feedback()
    if case=='no_wall':feedback['review'].pop('research_wall_deadline')
    elif case=='wrong_boot':feedback['review']['research_wall_deadline']['boot_id']='other-boot'
    elif case=='requested':feedback['review'].update(requested=True,enforced=True,reason='review_deadline_reached')
    elif case=='unknown_review':feedback['review'].update(requested=None,reason='current_review_observation_unavailable')
    elif case=='notice':feedback['budget']['notice']=dict(action='return_control',reason='real_notice')
    elif case=='unknown_field':feedback['review']['new_field']='preserve me'
    response=dict(code=0,result=dict(status='running',call_id='call-A',feedback=feedback,
        handoff=dict(action='poll_original',reason='same_turn_wait',same_turn_wait=True)))
    facts=applied_display_wall()
    if case=='no_fact':facts={}
    elif case=='wrong_call':facts['wall']['call_id']='call-B'
    elif case=='wrong_cutoff':facts['wall']['research_wall_deadline']['at_boottime']=1200.
    elif case=='unknown':response['result']['status']='unknown'
    elif case=='error':response['code']=2
    elif case=='finalize':response['result']['handoff'].update(action='finalize_response',reason='research_wall_deadline_reached')
    original=json.loads(json.dumps(response))
    monkeypatch.setattr(budget,'clock_stamp',forbidden)
    shown=bridge._stdout_result(response,tmp_path,wait_facts=facts)
    assert ('feedback' not in shown)==(case in {'ordinary','no_wall','unknown','error','finalize'})
    if case!='no_wall':
        assert feedback['review']['research_wall_deadline']['boot_id'] not in json.dumps(shown)
    assert response==original


@pytest.mark.parametrize('target,case',[
    ('reached','running'),
    *[('near',case) for case in ['running','known_success','collected_success','collected_failure','unknown','undelivered',
        'reserve','shared','progress','notification_failed','nondefault']],
])
def test_worker_stdout_soft_target_requires_exact_delivery_and_neutral_feedback(monkeypatch,tmp_path,target,case):
    from scidiscovery.research_loop import budget

    feedback=ordinary_display_feedback()
    feedback['budget'].update(target_state=target,soft_target_notice_consumed=True,
        review_request=dict(requested=True,reason='target_'+target,enforced=False))
    result=dict(status='running',call_id='call-A',feedback=feedback,
        handoff=dict(action='poll_original',reason='same_turn_wait',same_turn_wait=True))
    if case.startswith('collected_'):
        result.update(status='collected',state='known_success' if case=='collected_success' else 'known_failed')
        result['handoff'].update(action='consume_terminal',reason='original_terminal_verified')
    elif case=='known_success':
        result['status']='known_success'
        result['handoff'].update(action='consume_terminal',reason='original_terminal_verified')
    elif case=='unknown':result['status']='unknown'
    elif case=='undelivered':feedback['budget'].pop('soft_target_notice_consumed')
    elif case=='reserve':feedback['budget']['reserve_state']='reached'
    elif case in {'shared','progress'}:
        feedback['budget']['closeout_notices']={case:dict(cause='shared' if case=='shared' else 'node',text='Retain warning')}
    elif case=='notification_failed':
        feedback['budget']['notification_channel']=dict(status='unavailable',reason='helper_unavailable')
    elif case=='nondefault':feedback['budget']['target_kind']='final_a_token_target'
    response=dict(code=0,result=result)
    original=json.loads(json.dumps(response))
    monkeypatch.setattr(budget,'clock_stamp',forbidden)
    shown=bridge._stdout_result(response,tmp_path,wait_facts=applied_display_wall())
    assert ('feedback' not in shown)==(case in {'running','known_success','collected_success','collected_failure','unknown'})
    assert response==original


@pytest.mark.parametrize('accepted',['success','failure','unknown','conflict'])
def test_worker_stdout_projects_collected_original_state_before_soft_advice(monkeypatch,tmp_path,accepted):
    from scidiscovery.research_loop import budget

    directory,response=display_receipt(tmp_path)
    feedback=ordinary_display_feedback()
    feedback['budget'].update(target_state='near',soft_target_notice_consumed=True,
        review_request=dict(requested=True,reason='target_near',enforced=False))
    response['result']['feedback']=feedback
    row=response['result']['execution_facts']['calls'][0]
    if accepted=='failure':row.update(status='known_failed',native_state='failed',returncode=7)
    elif accepted=='unknown':row['status']='unknown'
    elif accepted=='conflict':response['result']['native_state']='failed'
    assert 'state' not in response['result']
    original=json.loads(json.dumps(response))
    monkeypatch.setattr(budget,'clock_stamp',forbidden)
    shown=bridge._stdout_result(response,directory)
    if accepted in {'success','failure'}:
        assert shown['state']==('known_success' if accepted=='success' else 'known_failed')
        assert shown['native_state']==('succeeded' if accepted=='success' else 'failed')
        assert 'feedback' not in shown and 'execution_facts' not in shown
        if accepted=='failure':assert shown['returncode']==7
    else:
        assert 'state' not in shown
        assert shown['execution_facts']==response['result']['execution_facts']
        shown_feedback=json.loads(json.dumps(feedback))
        shown_feedback.pop('qualification')
        shown_feedback['review'].pop('research_wall_deadline')
        assert shown['feedback']==shown_feedback
    assert response==original


@pytest.mark.parametrize('failed',[False,True])
def test_short_preview_preserves_ordinary_data_path_with_actual_receipt_space(tmp_path,failed):
    directory,response=display_receipt(tmp_path)
    result=response['result'];feedback=ordinary_display_feedback();result['feedback']=feedback
    if failed:
        result['execution_facts']['calls'][0].update(status='known_failed',native_state='failed',returncode=7)
        feedback['budget']['closeout_notices']=dict(shared=dict(text='Retain visible budget warning. '*28))
    else:
        result['status']='known_success'
    originals={}
    for item,text in zip(result['outputs'],['{"value":1}','short stderr\n','short stdout\n']):
        path=Path(item['path']);path.write_text(text);item['size_bytes']=len(text.encode())
        originals[path]=path.read_bytes()
    name='data/observed-structure.bin';path=Path(result['outputs'][0]['path']).parent/name
    result['outputs'].append(dict(name=name,path=str(path),size_bytes=1024,
        media_type='application/octet-stream',retention='retained_original'))
    original=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    assert [item['name'] for item in shown['outputs']]==[item['name'] for item in result['outputs']]
    assert 'outputs_omitted_count' not in shown
    assert {item['name'] for item in shown['output_preview']}=={
        'result.json','execution-logs/stderr.txt','execution-logs/stdout.txt'}
    assert ('feedback' in shown)==failed
    if failed:assert shown['feedback']['budget']['closeout_notices']==feedback['budget']['closeout_notices']
    target=2500+(bridge.FAILED_OUTPUT_PREVIEW_BYTES-bridge.OUTPUT_PREVIEW_BYTES if failed else 0)
    assert len(bridge._encoded(shown))<=target
    assert response==original and all(path.read_bytes()==raw for path,raw in originals.items())


def test_long_output_list_reserves_complete_generic_media_result_preview(tmp_path):
    directory,response=display_receipt(tmp_path)
    output=response['result']['outputs'][0];path=Path(output['path'])
    text='{"value":"'+'r'*1050+'"}'
    path.write_text(text);output.update(size_bytes=len(text.encode()),media_type='application/octet-stream')
    assert output['size_bytes']==1062
    for index in range(22):
        name=f'artifact-{index:02d}-'+('x'*50)+'.bin'
        response['result']['outputs'].append(dict(name=name,path=str(path.parent/name),size_bytes=1024,
            media_type='application/octet-stream',retention='retained_original'))
    original=json.loads(json.dumps(response))
    shown=bridge._stdout_result(response,directory)
    assert 0<shown['outputs_omitted_count']<25
    assert shown['outputs_omitted_count']+len(shown['outputs'])==25
    assert {item['name'] for item in shown['outputs']}>={
        'result.json','execution-logs/stderr.txt','execution-logs/stdout.txt'}
    assert shown['output_preview'][0]['text']==text
    assert shown['output_preview'][0]['truncated'] is False
    assert len(bridge._encoded(shown))<2500
    assert response==original and path.read_text()==text


def test_failed_stdout_preview_retains_final_error_after_serialized_truncation(tmp_path):
    directory,response=display_receipt(tmp_path)
    response['result']['execution_facts']['calls'][0].update(status='known_failed',native_state='failed',returncode=7)
    item=response['result']['outputs'][1];path=Path(item['path'])
    data=('earlier output\n'+'\\\"'*10_000+'\nFINAL SOLVER ERROR\n').encode()
    path.write_bytes(data);item.update(size_bytes=len(data),media_type='application/octet-stream')
    shown=bridge._stdout_result(response,directory)
    preview=shown['output_preview'][0]
    assert preview['name']=='execution-logs/stderr.txt'
    assert preview['text'].endswith('FINAL SOLVER ERROR\n') and preview['truncated'] is True
    assert len(bridge._encoded(shown['output_preview']))<=bridge.FAILED_OUTPUT_PREVIEW_BYTES
    assert shown['returncode']==7 and path.read_bytes()==data


@pytest.mark.parametrize('stderr,name', [
    ("AttributeError: module 'inspect' has no attribute 'cleandoc'", 'inspect.py'),
    ('  File "/scratch/code/statistics.py", line 1\nImportError: circular import', 'statistics.py'),
    ('  File "/scratch/code/route 2/statistics.py", line 1\nImportError: circular import', 'statistics.py'),
    ('  File "/scratch/code/model.py", line 1\nImportError: circular import', None),
    ('  File "/scratch/code/statistics.py", line 1\nValueError: bad input', None),
])
def test_import_hint_uses_existing_failed_stderr_without_mutating_receipt(tmp_path, stderr, name):
    directory,response=display_receipt(tmp_path)
    response['result']['execution_facts']['calls'][0].update(status='known_failed',native_state='failed',returncode=1)
    item=response['result']['outputs'][1]
    Path(item['path']).write_text(stderr)
    item['size_bytes']=len(stderr)
    shown=bridge._stdout_result(response,directory)
    assert 'import_hint' not in response['result']
    assert shown['returncode']==1 and shown['output_preview'][0]['text']==stderr
    if name:
        assert name in shown['import_hint'] and '/scratch/' not in shown['import_hint']
    else:
        assert 'import_hint' not in shown


def test_stdout_precedes_ordinary_text_and_generic_media_binary_is_rejected(tmp_path):
    (tmp_path/'ordinary.txt').write_text('ordinary text')
    (tmp_path/'stdout.txt').write_text('stdout first\n')
    (tmp_path/'result.json').write_bytes(b'looks textual\xff')
    outputs=[dict(name=name,size_bytes=(tmp_path/name).stat().st_size,
        media_type='application/octet-stream' if name!='ordinary.txt' else 'text/plain')
        for name in ['ordinary.txt','result.json','stdout.txt']]
    previews=bridge._stdout_preview(tmp_path,'.',outputs)
    assert [item['name'] for item in previews]==['stdout.txt','ordinary.txt']


def test_legal_utf8_preview_handles_bounded_character_edges_and_rejects_bad_bytes(tmp_path):
    path=tmp_path/'log.txt';data=('é'*40+'\nfinal error\n').encode();path.write_bytes(data)
    prefix=bridge._read_preview(tmp_path,'log.txt',len(data),17)
    tail=bridge._read_preview(tmp_path,'log.txt',len(data),18,tail=True)
    assert prefix==('é'*8,True)
    assert tail is not None and tail[0].endswith('final error\n')
    path.write_bytes(b'ordinary prefix\xff')
    assert bridge._read_preview(tmp_path,'log.txt',path.stat().st_size,100) is None


def test_query_display_keeps_zero_metrics_and_unknown_status_without_mutating_receipt(tmp_path):
    result=dict(state='unknown', evaluation_key=None, candidate_id=None, direction='minimize',
        metric=0, returncode=None, parent_candidate=None, result={'metric':None})
    shown=bridge._stdout_result({'code':0,'result':result},tmp_path,command='query')
    assert shown==dict(state='unknown',direction='minimize',metric=0,returncode=None,result={'metric':None})
    assert 'candidate_id' in result


def test_stdout_only_preview_uses_full_preview_budget_without_400b_truncation(tmp_path):
    directory,response=display_receipt(tmp_path)
    output_dir=directory.parent.parent/'work/retained-experiments/call-A/outputs'
    stdout_text='profile line: '+'x'*950+'\ndone\n'
    stdout_path=output_dir/'execution-logs/stdout.txt'
    stdout_path.write_text(stdout_text)
    stderr_path=output_dir/'execution-logs/stderr.txt'
    stderr_path.write_text('')
    response['result']['outputs']=[
        dict(name='execution-logs/stdout.txt',path=str(stdout_path),
            size_bytes=len(stdout_text.encode()),media_type='text/plain',retention='retained_original'),
        dict(name='execution-logs/stderr.txt',path=str(stderr_path),
            size_bytes=0,media_type='text/plain',retention='retained_original'),
    ]
    shown=bridge._stdout_result(response,directory)
    assert len(shown['output_preview'])==1
    preview=shown['output_preview'][0]
    assert preview['name']=='execution-logs/stdout.txt'
    assert preview['text']==stdout_text and preview['truncated'] is False
    assert len(bridge._encoded(shown['output_preview']))<=bridge.OUTPUT_PREVIEW_BYTES


@pytest.mark.parametrize('operation', ['run', 'query'])
@pytest.mark.parametrize('state,incomplete', [('known_success', False), ('known_success', True), ('known_failed', False)])
def test_blocking_collection_preserves_initiating_command_exit_code(monkeypatch,tmp_path,operation,state,incomplete):
    first=dict(code=int(operation=='run'),result=dict(state=state,call_id='call-A',
        registration=dict(status='incomplete',terminal_data='unavailable'),
        handoff=dict(action='reconcile_or_stop',reason='original_terminal_unverified')))
    final=dict(code=0,result=dict(status='collected',call_id='call-A',
        registration=dict(status='incomplete' if incomplete else 'complete',terminal_data='available'),
        handoff=dict(action='consume_terminal',reason='original_terminal_verified')))
    calls=[]
    def rpc(directory,arguments,*,deadline=None):
        calls.append(arguments)
        return [first,final][len(calls)-1]
    monkeypatch.setattr(bridge,'_client_rpc',rpc)
    arguments=['run','--script','test.py'] if operation=='run' else ['query','--call-id','call-A']
    result=bridge.client(tmp_path,arguments,same_turn_wait=True)
    assert calls==[arguments,['collect','--call-id','call-A']]
    assert result['code']==int(operation=='run' and (incomplete or state=='known_failed'))
    assert result['result']['registration']==final['result']['registration']


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
@pytest.mark.parametrize('mode', ['normal', 'cancel', 'timeout', 'body_error'])
def test_serve_reaps_bridge_before_checking_cleanup(tmp_path, monkeypatch, platform, mode):
    from contextlib import nullcontext
    from scidiscovery.research_loop import runtime

    receipt = dict(pid=100, task_ref='attempt', boot_id='boot', start_ticks=5, pgid=100, sid=100)
    c.write(tmp_path/'bridge-process.json', receipt)
    server = SimpleNamespace(directory=tmp_path, record=tmp_path, work=tmp_path, identity='attempt',
        config_sha256='digest', configuration=dict(execution_interface=dict(executor='docker_execution:experiment')))
    monkeypatch.setattr(bridge, '_server', lambda *args: (server, None))
    monkeypatch.setattr(bridge, 'sys', SimpleNamespace(platform=platform, executable=sys.executable))
    events = []
    live = {100, 101}

    def start(fd):
        os.write(fd, b'1')
        return 100

    def kill(pid, sig):
        events.append((pid, sig))
        if sig == signal.SIGKILL or mode == 'normal':
            live.remove(pid)
        if mode == 'normal':
            c.write(tmp_path/'bridge-outcome.json', dict(process=receipt, cleanup='observed_group_cleaned'))

    ready = os.pipe()
    monkeypatch.setattr(bridge, 'os', SimpleNamespace(pipe=lambda: ready, close=os.close, read=os.read,
        getpid=os.getpid, fork=lambda: start(ready[1]), kill=kill,
        WNOHANG=os.WNOHANG, waitpid=lambda pid, flags: events.append(('waitpid', pid)) or (pid, 0)))
    process = SimpleNamespace(stdin=SimpleNamespace(close=lambda: events.append('close')),
                              wait=lambda timeout: events.append(('wait', timeout)))
    def popen(argv, **kwargs):
        process.pid = start(kwargs['pass_fds'][0])
        return process

    monkeypatch.setattr(bridge, 'subprocess', SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE))
    monkeypatch.setattr(runtime, 'process_matches', lambda proc, identity: proc['pid'] in live)
    descendants = [dict(pid=101)] if mode == 'timeout' else []
    monkeypatch.setattr(bridge, '_descendants', lambda proc: descendants)
    ticks = iter([0, 6])
    monkeypatch.setattr(bridge, 'host_clock', SimpleNamespace(boottime=lambda: next(ticks)))
    timer = iter([0, 6])
    monkeypatch.setattr(bridge, 'time', SimpleNamespace(monotonic=lambda: next(timer)))

    stopped = bridge.stopped
    def check_cleanup(record, identity):
        events.append(('stopped', record, identity))
        stopped(record, identity)

    monkeypatch.setattr(bridge, 'stopped', check_cleanup)
    expected = nullcontext() if mode == 'normal' else pytest.raises(ValueError, match='cleanup is unconfirmed')
    if mode == 'body_error':
        expected = pytest.raises(RuntimeError, match='original failure')
    with expected as caught:
        with bridge.serve(tmp_path, None, tmp_path, launch=bridge.remote_only, cancelled=lambda: mode == 'cancel'):
            if mode == 'body_error':
                raise RuntimeError('original failure')
    if mode == 'body_error':
        assert isinstance(caught.value.__cause__, ValueError)
    signals = [(100, signal.SIGUSR1)]
    if mode != 'normal':
        signals.append((100, signal.SIGTERM))
        signals.extend((proc['pid'], signal.SIGKILL) for proc in descendants)
        signals.append((100, signal.SIGKILL))
    reap = ['close', ('wait', 5)] if platform == 'darwin' else [('waitpid', 100)]
    assert events == signals + reap + [('stopped', tmp_path, 'attempt')]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin session cleanup')
def test_bridge_denied_snapshot_and_surviving_group_are_unconfirmed(tmp_path, monkeypatch):
    import psutil
    from scidiscovery.research_loop import runtime, darwin_process
    receipt = dict(pid=100, task_ref='attempt', boot_id='boot', start_ticks=5,
                   start_ticks_source='darwin', pgid=100, sid=100)
    def denied(pid):
        raise psutil.AccessDenied(pid)
    monkeypatch.setattr(psutil, 'Process', denied)
    assert bridge._cleanup_bridge_children(receipt) == 'cleanup_unknown'
    c.write(tmp_path/'bridge-process.json', receipt)
    c.write(tmp_path/'bridge-outcome.json', dict(process=receipt, cleanup='observed_group_cleaned'))
    monkeypatch.setattr(runtime, 'process_matches', lambda *args: False)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pgid: False)
    with pytest.raises(ValueError, match='cleanup is unconfirmed'):
        bridge.stopped(tmp_path, 'attempt')


def test_fork_owner_reaps_even_when_bridge_receipt_is_unavailable(monkeypatch):
    events = []
    def wait(pid, flags):
        events.append(('wait', pid, flags))
        return (0 if flags else pid, 0)
    monkeypatch.setattr(bridge, 'os', SimpleNamespace(WNOHANG=os.WNOHANG, waitpid=wait,
        kill=lambda pid, sig: events.append(('kill', pid, sig))))
    ticks = iter([0, 6])
    monkeypatch.setattr(bridge, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    bridge._reap_bridge(100)
    assert events == [('wait', 100, os.WNOHANG), ('kill', 100, signal.SIGKILL), ('wait', 100, 0)]
