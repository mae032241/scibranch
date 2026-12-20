"""Exact quota Web recovery with an explicitly mechanical, offline native peer."""
import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from scidiscovery.research_loop import (backends, budget, continuation, contracts as c,
    controller, execution, instance_ui, native, runtime, ui_saved_status)
import quota_recovery_peer as peer
from test_automatic_new_context_fallback import cold_owner, queued_legacy_recovery
from test_instance_ui import session
from test_workspace_ui import controls, host, login, operator_key, request


def refused_scene(tmp_path, monkeypatch, *, same_session=False):
    """Retain the real cold-owner refusal before any explicit new request."""
    with monkeypatch.context() as seed:
        root, source, queued = queued_legacy_recovery(tmp_path, seed, same_session=same_session)
        cold_owner(root, seed)
        with pytest.raises(continuation.ResumeUnavailable, match='provider_quota_exhausted'):
            native.wait_native(root, 1)
    return root, source, queued


def quota_snapshot(root, queued):
    job = c.read(root/'jobs/001.json')
    safe = ui_saved_status._node(root, 1, job)
    owner = continuation.technical_stop(root, job, queued, c.native_outcome(queued))
    return safe, owner


@pytest.mark.parametrize('session_available', [False, True])
def test_quota_safe_projection_joins_owner_capability_without_reopening_session(
        tmp_path, monkeypatch, session_available):
    root, _, queued = refused_scene(tmp_path, monkeypatch, same_session=True)
    job = c.read(root/'jobs/001.json')
    settings = c.settings_for_job
    monkeypatch.setattr(c, 'settings_for_job', lambda *args, **kwargs:
        dict(settings(*args, **kwargs), resume_policy=dict(max_attempts=2)))
    # This mechanical fixture declares the resume transport it validates.
    monkeypatch.setattr(backends.Protocol, 'supports_resume', property(lambda self: True))
    capability = backends.Protocol.recovery_capability
    monkeypatch.setattr(backends.Protocol, 'recovery_capability', lambda self, kind:
        dict(status='supported') if kind == 'resume' else capability(self, kind))
    acquired = []
    def validate(self, value, workspace, home):
        acquired.append(value)
        if not session_available:
            raise ValueError('Mechanical retained session is unavailable')
        assert value['thread_id'] == 'retained-original-thread'
        assert workspace == c.workspace(root, 1) and str(home) == value['home']
    monkeypatch.setattr(backends.Protocol, 'validate_resume_session', validate)
    owner, facts = continuation.technical_stop_facts(root, job, queued, c.native_outcome(queued))
    assert len(acquired) == 1
    assert owner['session_available'] is session_available
    assert owner['new_context'] is not session_available
    assert (facts['session'] is not None) is session_available
    safe = ui_saved_status._node(root, 1, job)
    assert len(acquired) == 1  # Rootless saved projection never accepts sessions.
    assert safe['technical_stop']['new_context'] is True
    assert safe['technical_stop']['recovery_available'] is False
    host, cookie = session(root, operator_key(tmp_path))
    try:
        snapshot = host._snapshot()
        snapshot['view'].update(nodes=[safe], paused=False, correction={})
        snapshot.update(conclusion=None, final=None, operation=dict(status='applied',
            kind='controller', result=dict(technical_stop=owner)), operations=[])
        selected = host._technical_stop(snapshot)
        assert selected == owner and selected['recovery_available'] is True
        with monkeypatch.context() as pure:
            pure.setattr(c, 'read', lambda *args: pytest.fail('UI reopened an original'))
            markup = str(host._primary(host._browser(cookie), True, snapshot,
                dict(state='technical_pause', display=dict(current=safe))))
        assert 'name="after_interrupt" value="1"' in markup
        assert 'name="new_context" value="1"' in markup
        assert ('name="new_context" value="0"' in markup) is session_available
        assert len(acquired) == 1
    finally:
        host.translation.close()


@pytest.mark.parametrize('receipt', ['absent', 'unrelated', 'old', 'refused'])
def test_quota_without_current_positive_owner_offers_only_explicit_recheck(
        tmp_path, monkeypatch, receipt):
    root, _, queued = refused_scene(tmp_path, monkeypatch)
    safe, owner = quota_snapshot(root, queued)
    reported = copy.deepcopy(owner)
    if receipt == 'unrelated':
        operation = dict(status='applied', kind='pause', result=dict(status='paused'))
    else:
        if receipt == 'old':
            reported['pending_step'] += 1
            reported['expected_attempt'] += 1
        elif receipt == 'refused':
            reported.update(recovery_available=False, supported_actions=[])
        operation = dict(status='applied', kind='controller',
            result=dict(technical_stop=reported)) if receipt != 'absent' else None
    host, cookie = session(root, operator_key(tmp_path))
    try:
        snapshot = host._snapshot()
        snapshot['view'].update(nodes=[safe], paused=False, correction={})
        snapshot.update(conclusion=None, final=None, operation=operation, operations=[])
        with monkeypatch.context() as pure:
            pure.setattr(c, 'read', lambda *args: pytest.fail('UI reopened an original'))
            pure.setattr(backends.Protocol, 'validate_resume_session',
                lambda *args: pytest.fail('UI validated session metadata'))
            selected = host._technical_stop(snapshot)
            assert selected['recovery_available'] is False
            assert selected['supported_actions'] == [] and selected['show_recheck_form'] is True
            markup = str(host._primary(host._browser(cookie), True, snapshot,
                dict(state='technical_pause', display=dict(current=safe))))
            readonly = str(host._primary(host._browser(cookie), False, snapshot,
                dict(state='technical_pause', display=dict(current=safe))))
        assert 'name="after_interrupt" value="1"' in markup
        assert 'name="new_context" value="1"' in markup
        assert 'name="new_context" value="0"' not in markup
        assert 'action="/control/' not in readonly
    finally:
        host.translation.close()


@pytest.mark.parametrize('changed', ['pending_role', 'pending_step', 'expected_attempt',
    'task_ref', 'native_intent_ref', 'repair_scope', 'reason', 'phase'])
def test_quota_stale_or_foreign_owner_binding_never_grants_recovery(tmp_path, monkeypatch, changed):
    root, _, queued = refused_scene(tmp_path, monkeypatch)
    safe, owner = quota_snapshot(root, queued)
    assert owner['recovery_available'] is True
    foreign = copy.deepcopy(owner)
    foreign[changed] = ({'path': '/foreign/original'} if changed.endswith('_ref') else
        owner[changed] + 1 if type(owner[changed]) is int else 'foreign')
    snapshot = dict(view=dict(nodes=[safe]), operation=dict(result=dict(technical_stop=foreign)))
    result = instance_ui.InstanceUI._technical_stop(snapshot)
    assert result['recovery_available'] is False and result['supported_actions'] == []
    # A conflicting original at the same step/attempt remains blocked. Other
    # mismatched receipts cannot admit execution, but the current typed source
    # still permits an explicit request to its owner.
    assert result['show_recheck_form'] is (changed != 'native_intent_ref')


@pytest.mark.parametrize('changed', ['role', 'step', 'continuations', 'task_ref', 'native_intent_ref'])
def test_quota_recheck_rejects_mismatched_current_source(tmp_path, monkeypatch, changed):
    root, _, queued = refused_scene(tmp_path, monkeypatch)
    safe, owner = quota_snapshot(root, queued)
    if changed == 'native_intent_ref':
        safe['technical_stop']['native_intent_ref'] = dict(path='/foreign/native-intent.json')
    else:
        safe[changed] = ({'path': '/foreign/task.json'} if changed == 'task_ref' else
            safe[changed]+1 if type(safe[changed]) is int else 'foreign')
    host, cookie = session(root, operator_key(tmp_path))
    try:
        snapshot = host._snapshot()
        snapshot['view'].update(nodes=[safe], paused=False, correction={})
        snapshot.update(conclusion=None, final=None, operations=[],
            operation=dict(result=dict(technical_stop=owner)))
        result = host._technical_stop(snapshot)
        assert result['recovery_available'] is False and result['show_recheck_form'] is False
        markup = str(host._primary(host._browser(cookie), True, snapshot,
            dict(state='technical_pause', display=dict(current=safe))))
        assert 'action="/control/' not in markup
        assert 'action="/control/resume"' not in host._more_actions(host._browser(cookie), snapshot, step=1)
    finally:
        host.translation.close()


def test_quota_nonempty_foreign_thread_is_explicit_new_context(tmp_path, monkeypatch):
    root, _, queued = web_scene(tmp_path, monkeypatch, same_session=True)
    peer.install(monkeypatch)
    job = c.read(root/'jobs/001.json')
    original = c.read(queued/'native-intent.json')
    outcome = c.native_outcome(queued)
    positive = continuation.technical_stop(root, job, queued, outcome)
    assert positive['session_available'] is True and positive['new_context'] is False
    # Keep the accepted session dict and exact original unchanged; change the
    # backend's mutable thread evidence, which the owner must actually validate.
    c.write(Path(original['session']['path']), dict(thread_id='foreign-thread',
        workspace=str(c.workspace(root, 1))))
    with pytest.raises(continuation.ResumeUnavailable, match='worker_resume_metadata_unavailable') as failure:
        continuation._automatic_session_from_facts(root, 1, outcome,
            original=original, policy=c.settings(root))
    assert isinstance(failure.value.__cause__,ValueError)
    assert 'thread/workspace changed' in str(failure.value.__cause__)
    stopped = continuation.technical_stop(root, job, queued, outcome)
    assert stopped['session_available'] is False and stopped['new_context'] is True
    assert stopped['recovery_available'] is True


LAUNCHER = '''import json,pathlib,sys
request=json.loads(sys.stdin.read())
assert request['protocol']=='scidiscovery-agent-v1'
work=pathlib.Path(request['workspace'])
with (work/'work/mechanical-launches.jsonl').open('a') as stream:
 stream.write(json.dumps(dict(argv=sys.argv[1:],workspace=request['workspace']))+'\\n')
payload=dict(summary='Mechanical recovery',scientific_result='Offline transport completed.',
 limitations=['No scientific or provider qualification.'],implementation_selection=None,
 search_plan=None,next_action='wait',route_reason='Mechanical fixture complete')
print(json.dumps(dict(type='result',result=payload)),flush=True)
print(json.dumps(dict(type='completed',usage=dict(input_tokens=7,cached_input_tokens=2,output_tokens=1))),flush=True)
'''


def web_scene(tmp_path, monkeypatch, *, same_session, seed_receipt=True):
    """Freeze the explicit mechanical transport before accepting old slots."""
    prepare = controller.prepare
    with monkeypatch.context() as seed:
        peer.install(seed)
        def declared(root, objective, public, launcher, **options):
            Path(launcher[1]).write_text(LAUNCHER)
            return prepare(root, objective, public, launcher, resume_policy=peer.POLICY, **options)
        seed.setattr(controller, 'prepare', declared)
        root, source, queued = refused_scene(tmp_path, seed, same_session=same_session)
        if same_session:
            value = c.read(queued/'native-intent.json')['session']
            c.write(Path(value['path']), dict(thread_id=value['thread_id'],workspace=str(c.workspace(root, 1))))
        if seed_receipt:
            owner = continuation.technical_stop(root, c.read(root/'jobs/001.json'), queued, c.native_outcome(queued))
            assert owner['session_available'] is same_session
            # A saved, owner-produced status is the UI's starting observation.
            c.write(root/'host-control/operations'/('0'*32+'.json'), dict(operation_id='0'*32,
                kind='controller', status='applied', sequence=1, action=dict(kind='run'),
                result=dict(status='technical_pause', technical_stop=owner)))
    return root, source, queued


def native_failure_scene(tmp_path,monkeypatch,*,same_session):
    """A compact stopped-writer fixture, followed by the real recovery owner."""
    from scidiscovery.research_loop import native_recovery
    prepare=controller.prepare
    def bounded(*args,**options):
        options['resume_policy']=dict(options['resume_policy'],
            automatic_recovery=native_recovery.policy(dict(max_attempts=1)))
        return prepare(*args,**options)
    with monkeypatch.context() as configured:
        configured.setattr(controller,'prepare',bounded)
        root,source,queued=web_scene(tmp_path,configured,same_session=same_session,seed_receipt=False)
    stopped=c.read(queued/'native-outcome.json')
    stopped.pop('provider_quota_source',None)
    stopped.update(returncode=1,native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        stop_reason='native_failure_event',native_activity_observed=False,
        native_failure=native_recovery.classify(dict(type='turn.failed',code='unclassified_fixture_failure')))
    c.write(queued/'native-outcome.json',stopped)
    with monkeypatch.context() as owner:
        peer.install(owner)
        decision=continuation.automatic_decision(root,1)
        assert decision['action']=='stop'
        schedule,saved=controller._recovery_state(root,1,decision)
        saved.update(status='paused' if (root/'pause.request').exists() else 'stopped',
            next_attempt_at=None,limitation=decision['reason'])
        c.write(schedule,saved)
        view=continuation.technical_stop(root,c.read(root/'jobs/001.json'),queued,c.native_outcome(queued))
    assert view['phase']=='native_failure' and view['session_available'] is same_session
    assert view['recovery_available'] and view['new_context'] is not same_session
    safe=ui_saved_status._node(root,1,c.read(root/'jobs/001.json'))
    assert safe['technical_stop']['reason']==view['reason']
    c.write(root/'host-control/operations'/('0'*32+'.json'),dict(operation_id='0'*32,
        kind='controller',status='applied',sequence=1,action=dict(kind='run'),
        result=dict(status='technical_pause',technical_stop=view)))
    return root,source,queued


def assert_failure_successor(root,source,queued,operation,*,same_session,originals):
    assert operation['status']=='applied',operation.get('error',operation)
    assert (root/'pause.request').read_text() == 'Mechanical peer completed'
    assert operation['action']['native_intent_ref']==c.record_ref(queued/'native-intent.json')
    assert operation['action']['expected_attempt']==1 and operation['action']['after_interrupt'] is True
    assert operation['action']['new_context'] is not same_session
    successor=source/'continuations/002'
    intent=c.read(successor/'native-intent.json')
    assert intent['continuation_kind']=='reentry'
    assert intent['context_mode']==('same_session' if same_session else 'new_context')
    assert intent['recovery_new_context'] is not same_session
    prior=c.read(queued/'native-intent.json')
    assert intent['task_ref']==prior['task_ref'] and intent['native_profile']==prior['native_profile']
    assert intent['budget_slice']['previous_seconds']>=prior['budget_slice']['previous_seconds']
    assert intent['budget_slice']['previous_tokens']>=prior['budget_slice']['previous_tokens']
    result=c.native_outcome(successor)
    assert result['returncode']==0 and result['terminal_observed'] is True
    assert result['cleanup']=='observed_group_cleaned'
    if sys.platform == 'darwin':
        assert result['shared_inputs']['enforcement'] == 'mac_command'
    launches=[json.loads(line) for line in (c.workspace(root, 1)/'work/mechanical-launches.jsonl').read_text().splitlines()]
    assert len(launches)==1
    assert launches[0]['argv']==(['--mechanical-resume','retained-original-thread'] if same_session else [])
    assert {path:path.read_bytes() for path in originals}==originals
    assert not (queued/'usage.json').exists() and native.usage(root)['unknown_steps']==[1]


@contextmanager
def mechanical_host(root, key, monkeypatch):
    """Real UI socket and detached owners, with backend-only fixture bootstrap."""
    popen = subprocess.Popen
    def bootstrap(args, *positional, **options):
        if isinstance(args, list) and args[:3] == [sys.executable, '-m', 'scidiscovery.research_loop.cli']:
            args = [sys.executable, str(Path(peer.__file__).resolve()), *args[2:]]
        return popen(args, *positional, **options)
    with monkeypatch.context() as boot:
        boot.setattr(subprocess, 'Popen', bootstrap)
        with host(root, key, workspace=False) as running:
            try:
                yield running
            except BaseException:
                retain_failure(root)
                raise
            finally:
                # A failed assertion or timeout must also stop precisely this
                # fixture's detached controller and its sole possible successor.
                for path in (root/'host-control/operations').glob('*.json'):
                    operation = c.read(path)
                    if operation.get('process') is not None:
                        runtime.stop_bound_group(operation['process'], operation['operation_id'])
                successor = root/'native-evidence/001/continuations/002'
                binding = dict(path=str(successor/'native-intent.json'))
                for name in ('native-process.json', 'bridge-process.json',
                        'runner-process.json', 'watchdog-process.json'):
                    path = successor/name
                    if path.exists():
                        runtime.stop_bound_group(c.read(c.regular(path)), binding)


def retain_failure(root):
    """Retain only explicit fixture originals before the runner removes tmp."""
    selected = os.environ.get('SCID_TEST_LOG_DIR')
    if selected is None:
        return
    directory = Path(selected)/('quota-recovery-'+root.parent.name)
    directory.mkdir(parents=True, exist_ok=True)
    records = [root/'native-evidence/001',
        root/'native-evidence/001/continuations/001',
        root/'native-evidence/001/continuations/002']
    paths = [(f'attempt-{number}-{name}', record/name)
        for number, record in enumerate(records)
        for name in ('native-intent.json', 'native-outcome.json', 'native.stderr',
            'runner.stderr', 'watchdog.stderr', 'runner-process.json',
            'native-process.json', 'bridge-process.json', 'watchdog-process.json')]
    paths.extend((path.name, path) for path in (root/'host-control/operations').glob('*.json'))
    manifest = dict(controller_stderr='not retained by production detached owner', files=[])
    for name, path in paths:
        try:
            with c.regular(path).open('rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                stream.seek(max(0, size-32768))
                data = stream.read(32768)
        except (FileNotFoundError, ValueError):
            manifest['files'].append(dict(name=name, present=False))
            continue
        (directory/name).write_bytes(data)
        manifest['files'].append(dict(name=name, present=True, total_bytes=size,
            retained_tail_bytes=len(data)))
    (directory/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')


def terminal_operation(root, *, timeout=15):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        operations = [c.read(path) for path in (root/'host-control/operations').glob('*.json')
            if path.stem != '0'*32]
        if operations and operations[-1]['status'] in {'applied', 'failed'}:
            return operations[-1]
        time.sleep(.05)
    pytest.fail('Detached mechanical recovery did not reach a terminal operation')


def assert_successor(root, source, queued, operation, *, same_session, originals):
    assert operation['status'] == 'applied', operation.get('error', operation)
    assert (root/'pause.request').read_text() == 'Mechanical peer completed'
    assert operation['action']['after_interrupt'] is True
    assert operation['action']['new_context'] is not same_session
    assert operation['action']['native_intent_ref'] == c.record_ref(queued/'native-intent.json')
    successor = source/'continuations/002'
    intent = c.read(successor/'native-intent.json')
    assert intent['continuation_kind'] == 'operator_resume'
    assert intent['operator_resume']['source_attempt'] == 1
    assert intent['context_mode'] == ('same_session' if same_session else 'new_context')
    assert intent['task_ref'] == c.record_ref(root/'jobs/001.json')
    assert intent['native_profile'] == c.read(queued/'native-intent.json')['native_profile']
    assert intent['budget_slice']['previous_seconds'] >= c.read(queued/'native-outcome.json')['budget_slice']['advance_seconds']
    outcome = c.native_outcome(successor)
    assert outcome['returncode'] == 0 and outcome['terminal_observed'] is True
    assert outcome['cleanup'] == 'observed_group_cleaned'
    if sys.platform == 'darwin':
        assert outcome['shared_inputs']['enforcement'] == 'mac_command'
    launches = [json.loads(line) for line in (c.workspace(root, 1)/'work/mechanical-launches.jsonl').read_text().splitlines()]
    assert len(launches) == 1
    assert launches[0]['argv'] == (['--mechanical-resume', 'retained-original-thread'] if same_session else [])
    assert {path: path.read_bytes() for path in originals} == originals
    assert not (queued/'usage.json').exists() and native.usage(root)['unknown_steps'] == [1]
    return successor


@pytest.mark.process_e2e
@pytest.mark.parametrize('same_session,seed_receipt', [(False, True), (True, True), (False, False)])
def test_http_quota_form_reaches_actual_background_resume_owner(
        tmp_path, monkeypatch, same_session, seed_receipt):
    root, source, queued = web_scene(tmp_path, monkeypatch,
        same_session=same_session, seed_receipt=seed_receipt)
    if not seed_receipt:
        assert list((root/'host-control/operations').glob('*.json')) == []
    originals = {path: path.read_bytes() for path in (source/'native-intent.json',
        source/'native-outcome.json', queued/'native-intent.json', queued/'native-outcome.json')}
    with mechanical_host(root, operator_key(tmp_path), monkeypatch) as (connection, url, _):
        cookie = login(connection, url)
        status, page, _ = request(connection, 'GET', '/', cookie=cookie)
        assert status == 200
        if not seed_receipt:
            assert list((root/'host-control/operations').glob('*.json')) == []
            assert b'name="new_context" value="0"' not in page
            status, node, _ = request(connection, 'GET', '/nodes/1', cookie=cookie)
            assert status == 200 and b'href="/">' in node
            assert b'action="/control/resume"' not in node
            assert list((root/'host-control/operations').glob('*.json')) == []
        fields = controls(page, 'resume')
        # The first owner-provided choice uses the verified inherited session.
        if same_session:
            from test_workspace_ui import form
            fields = form(page, 'resume')
        assert fields['after_interrupt'] == '1' and fields['expected_attempt'] == '1'
        assert fields['new_context'] == ('0' if same_session else '1')
        response = request(connection, 'POST', '/control/resume', cookie=cookie,
            fields=fields, origin='http://'+url.netloc)
        assert response[0] == 303  # HTTP acceptance is separate from the owner result.
        operation = terminal_operation(root)
        assert_successor(root, source, queued, operation, same_session=same_session, originals=originals)
        assert request(connection, 'POST', '/control/resume', cookie=cookie,
            fields=fields, origin='http://'+url.netloc)[0] == 303
        assert terminal_operation(root)['operation_id'] == operation['operation_id']
        assert len(execution.records(root, 1)) == 3
        assert len((c.workspace(root, 1)/'work/mechanical-launches.jsonl').read_text().splitlines()) == 1


@pytest.mark.process_e2e
def test_http_cold_quota_recheck_retains_owner_missing_process_receipt_refusal(tmp_path, monkeypatch):
    root, source, queued = web_scene(tmp_path, monkeypatch, same_session=False, seed_receipt=False)
    (queued/'watchdog-process.json').unlink()
    originals = {path: path.read_bytes() for path in (source/'native-intent.json',
        source/'native-outcome.json', queued/'native-intent.json', queued/'native-outcome.json')}
    with mechanical_host(root, operator_key(tmp_path), monkeypatch) as (connection, url, _):
        cookie = login(connection, url)
        status, page, _ = request(connection, 'GET', '/', cookie=cookie)
        assert status == 200
        assert list((root/'host-control/operations').glob('*.json')) == []
        fields = controls(page, 'resume')
        assert fields['after_interrupt'] == '1' and fields['new_context'] == '1'
        assert request(connection, 'POST', '/control/resume', cookie=cookie,
            fields=fields, origin='http://'+url.netloc)[0] == 303
        operation = terminal_operation(root)
        assert operation['status'] == 'applied'
        assert operation['result']['status'] == 'worker_resume_unavailable'
        assert operation['result']['reason'] == 'operator_resume_quota_stop_process_receipt_missing'
        assert operation['action']['native_intent_ref'] == c.record_ref(queued/'native-intent.json')
        assert not (source/'continuations/002').exists() and len(execution.records(root, 1)) == 2
        assert not (c.workspace(root, 1)/'work/mechanical-launches.jsonl').exists()
        assert {path: path.read_bytes() for path in originals} == originals
        status, page, _ = request(connection, 'GET', '/', cookie=cookie)
        assert status == 200
        assert b'name="new_context" value="0"' not in page


@pytest.mark.process_e2e
@pytest.mark.parametrize('same_session',[False,True])
def test_http_native_failure_form_reaches_matching_context_and_exact_owner(tmp_path,monkeypatch,same_session):
    root,source,queued=native_failure_scene(tmp_path,monkeypatch,same_session=same_session)
    originals={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json',
        queued/'native-intent.json',queued/'native-outcome.json')}
    with mechanical_host(root,operator_key(tmp_path),monkeypatch) as (connection,url,_):
        cookie=login(connection,url)
        status,page,_=request(connection,'GET','/',cookie=cookie)
        assert status==200
        label='优先原会话恢复同一任务' if same_session else '使用新上下文恢复同一任务'
        assert label.encode() in page
        fields=controls(page,'resume')
        assert fields['new_context']==('0' if same_session else '1')
        assert fields['expected_attempt']=='1' and fields['after_interrupt']=='1'
        assert json.loads(fields['native_intent_ref'])==c.record_ref(queued/'native-intent.json')
        assert request(connection,'POST','/control/resume',cookie=cookie,fields=fields,
            origin='http://'+url.netloc)[0]==303
        operation=terminal_operation(root)
        assert_failure_successor(root,source,queued,operation,same_session=same_session,originals=originals)
        assert request(connection,'POST','/control/resume',cookie=cookie,fields=fields,
            origin='http://'+url.netloc)[0]==303
        assert terminal_operation(root)['operation_id']==operation['operation_id']
        assert len(execution.records(root,1))==3
        assert len((c.workspace(root, 1)/'work/mechanical-launches.jsonl').read_text().splitlines())==1


@pytest.mark.parametrize('blocked', ['stale_attempt', 'foreign_ref', 'live_writer',
    'missing_watchdog', 'budget'])
def test_quota_resume_rechecks_exact_source_process_and_budget(tmp_path, monkeypatch, blocked):
    root, source, queued = refused_scene(tmp_path, monkeypatch)
    options = dict(after_interrupt=True, expected_attempt=1, new_context=True,
        native_intent_ref=c.record_ref(queued/'native-intent.json'))
    if blocked == 'stale_attempt':
        options['expected_attempt'] = 2
    elif blocked == 'foreign_ref':
        options['native_intent_ref'] = dict(path='/foreign/native-intent.json')
    elif blocked == 'live_writer':
        c.write(queued/'runner-process.json', runtime.process_identity(os.getpid(), execution.identity(root, 1, 1)))
    elif blocked == 'missing_watchdog':
        (queued/'watchdog-process.json').unlink()
    else:
        monkeypatch.setattr(budget, 'used_steps', lambda *args, **kwargs: budget.step_limit(root))
    originals = {path: path.read_bytes() for path in (queued/'native-intent.json', queued/'native-outcome.json')}
    monkeypatch.setattr(runtime, 'start', lambda *args: pytest.fail('Refused quota recovery launched'))
    with pytest.raises((continuation.ResumeUnavailable, budget.NodeBudgetUnavailable)):
        continuation.start(root, 1, **options)
    assert not (source/'continuations/002').exists()
    assert {path: path.read_bytes() for path in originals} == originals


@contextmanager
def chrome_page(tmp_path):
    """Use existing Chrome's CDP pipe; no dependency install or new sandbox flags."""
    chrome = shutil.which('google-chrome') or shutil.which('chromium')
    if chrome is None:
        pytest.skip('An existing Chrome/Chromium is required; never installs one')
    with tempfile.TemporaryDirectory(prefix='scid-quota-browser-', dir='/tmp') as directory:
        browser = None
        try:
            with (tmp_path/'quota-chrome.stderr').open('wb') as diagnostics:
                browser = subprocess.Popen(['bash', '-c', 'exec 3<&0 4>&1; exec "$@"', 'browser', chrome,
                    '--headless', '--no-first-run', '--no-default-browser-check',
                    '--disable-background-networking', '--disable-component-update',
                    '--disable-extensions', '--disable-sync', '--disable-dev-shm-usage',
                    '--renderer-process-limit=1', '--disable-features=BackForwardCache',
                    '--remote-debugging-pipe', '--user-data-dir='+directory+'/profile', 'about:blank'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                    start_new_session=True, env=dict(os.environ, TMPDIR=directory,
                        XDG_CONFIG_HOME=directory+'/config'))
                sequence = 0
                pending = bytearray()
                def call(method, params=None, session_id=None):
                    nonlocal sequence
                    sequence += 1
                    message = dict(id=sequence, method=method, params=params or {})
                    if session_id is not None:
                        message['sessionId'] = session_id
                    browser.stdin.write(json.dumps(message).encode()+b'\0')
                    browser.stdin.flush()
                    deadline = time.monotonic()+10
                    while time.monotonic() < deadline:
                        while b'\0' in pending:
                            packet, _, remaining = pending.partition(b'\0')
                            pending[:] = remaining
                            reply = json.loads(packet)
                            if reply.get('id') == sequence:
                                assert 'error' not in reply, reply
                                return reply['result']
                        if select.select([browser.stdout], [], [], .1)[0]:
                            chunk = os.read(browser.stdout.fileno(), 65536)
                            assert chunk, 'Chrome exited before the real form interaction'
                            pending.extend(chunk)
                    pytest.fail('Chrome command timed out: '+method)
                page = next(row for row in call('Target.getTargets')['targetInfos'] if row['type'] == 'page')
                session_id = call('Target.attachToTarget', dict(targetId=page['targetId'], flatten=True))['sessionId']
                def evaluate(expression):
                    result = call('Runtime.evaluate', dict(expression=expression, returnByValue=True), session_id)
                    assert 'exceptionDetails' not in result, result
                    return result['result'].get('value')
                def wait_for(expression):
                    deadline = time.monotonic()+8
                    while time.monotonic() < deadline:
                        if evaluate(expression):
                            return
                        time.sleep(.05)
                    pytest.fail('Chrome did not reach the expected native form state')
                yield call, session_id, evaluate, wait_for
        finally:
            if browser is not None:
                try:
                    os.killpg(browser.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    browser.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(browser.pid, signal.SIGKILL)
                    browser.wait(timeout=3)
                browser.stdin.close()
                browser.stdout.close()


@pytest.mark.process_e2e
def test_chrome_clicks_quota_resume_form_into_actual_background_owner(tmp_path, monkeypatch):
    if os.environ.get('SCID_RUN_BROWSER_CHECK') != '1':
        pytest.skip('Real browser check is opt-in: SCID_RUN_BROWSER_CHECK=1; use the resource supervisor')
    root, source, queued = web_scene(tmp_path, monkeypatch, same_session=False, seed_receipt=False)
    assert list((root/'host-control/operations').glob('*.json')) == []
    originals = {path: path.read_bytes() for path in (source/'native-intent.json',
        source/'native-outcome.json', queued/'native-intent.json', queued/'native-outcome.json')}
    with mechanical_host(root, operator_key(tmp_path), monkeypatch) as (_, url, endpoint):
        with chrome_page(tmp_path) as (call, session_id, evaluate, wait_for):
            call('Page.navigate', dict(url=endpoint['management_url']), session_id)
            wait_for('location.pathname === "/" && document.readyState === "complete" && '
                'document.querySelectorAll(\'form[action="/control/resume"]\').length === 1')
            assert list((root/'host-control/operations').glob('*.json')) == []
            assert evaluate('document.querySelector(\'form[action="/control/resume"] input[name="after_interrupt"]\').value') == '1'
            assert evaluate('document.querySelector(\'form[action="/control/resume"] input[name="new_context"]\').value') == '1'
            evaluate('document.querySelector(\'form[action="/control/resume"] button[type="submit"]\').click(); true')
            operation = terminal_operation(root)
            assert_successor(root, source, queued, operation, same_session=False, originals=originals)


@pytest.mark.process_e2e
def test_chrome_clicks_native_failure_fresh_form_into_actual_owner(tmp_path,monkeypatch):
    if os.environ.get('SCID_RUN_BROWSER_CHECK')!='1':
        pytest.skip('Real browser check is opt-in: SCID_RUN_BROWSER_CHECK=1; use the resource supervisor')
    root,source,queued=native_failure_scene(tmp_path,monkeypatch,same_session=False)
    originals={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json',
        queued/'native-intent.json',queued/'native-outcome.json')}
    with mechanical_host(root,operator_key(tmp_path),monkeypatch) as (_,url,endpoint):
        with chrome_page(tmp_path) as (call,session_id,evaluate,wait_for):
            call('Page.navigate',dict(url=endpoint['management_url']),session_id)
            wait_for('location.pathname === "/" && document.readyState === "complete" && '
                'document.querySelector(\'form[action="/control/resume"] button[type="submit"]\') !== null')
            assert evaluate('document.querySelector(\'form[action="/control/resume"] input[name="new_context"]\').value')=='1'
            assert json.loads(evaluate('document.querySelector(\'form[action="/control/resume"] input[name="native_intent_ref"]\').value'))==c.record_ref(queued/'native-intent.json')
            evaluate('document.querySelector(\'form[action="/control/resume"] button[type="submit"]\').click(); true')
            assert_failure_successor(root,source,queued,terminal_operation(root),same_session=False,originals=originals)


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS Protocol launch')
@pytest.mark.parametrize('same_session', [False, True])
@pytest.mark.parametrize('scene', [web_scene, native_failure_scene])
def test_recovery_successor_reaches_mac_command_once(tmp_path, monkeypatch, same_session, scene):
    from scidiscovery.research_loop import mac_input_view
    root, _, queued = scene(tmp_path, monkeypatch, same_session=same_session)
    peer.install(monkeypatch)
    calls = cold_owner(root, monkeypatch)
    work = c.workspace(root, 1)
    commands = []

    def capture(args, **kwargs):
        commands.append(args)
        assert args[0] == '/usr/bin/sandbox-exec'
        assert mac_input_view.registered(root, work)
        raise OSError('Stopped at Protocol process boundary')

    monkeypatch.setattr(subprocess, 'Popen', capture)
    with pytest.raises(OSError, match='Stopped at Protocol process boundary'):
        continuation.start(root, 1, after_interrupt=True, expected_attempt=1,
            new_context=not same_session, native_intent_ref=c.record_ref(queued/'native-intent.json'))
    assert calls == [2] and len(commands) == 1
    command, = commands
    suffix = ['--mechanical-resume', 'retained-original-thread'] if same_session else []
    assert command[command.index('-p')+2:] == [sys.executable, str(tmp_path/'launcher.py'), *suffix]
    assert not mac_input_view.registered(root, work)
