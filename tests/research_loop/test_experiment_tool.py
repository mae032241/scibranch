import json
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import backends, experiment_tool, shared_input_views
from scidiscovery.research_loop import worker_execution_bridge as bridge


@pytest.mark.parametrize(('settings', 'seconds'), [
    ({}, bridge.WAIT_SECONDS + 30),
    (dict(max_seconds=7200), 7230),
    (dict(max_seconds=None, execution_config=dict(configuration=dict(
        max_seconds=7200, collection_seconds=300))), 7530),
    (dict(max_seconds=8000, execution_config=dict(configuration=dict(
        max_seconds=7200, collection_seconds=300))), 8030),
])
def test_transport_guard_covers_declared_execution_and_shared_budget(settings, seconds):
    assert experiment_tool.client_timeout_seconds(settings) == seconds
    assert seconds > 360


@pytest.mark.parametrize('seconds', [10**1000, experiment_tool.MAX_TIMEOUT_SECONDS])
def test_transport_guard_caps_extreme_budget_without_rejecting_the_trial(seconds):
    client = experiment_tool.client_timeout_seconds(dict(max_seconds=seconds))
    assert client + experiment_tool.TOOL_TIMEOUT_MARGIN_SECONDS == experiment_tool.MAX_TIMEOUT_SECONDS


def test_large_transport_guard_uses_bounded_poll_intervals_without_losing_receipt(monkeypatch):
    clock = iter((0., 0., float(bridge.WAIT_SECONDS), float(bridge.WAIT_SECONDS)))
    monkeypatch.setattr(experiment_tool.time, 'monotonic', lambda: next(clock))
    receipt = b'{"status":"collected","call_id":"original"}'
    class Process:
        args = ['exp', 'run']
        waits = []
        def communicate(self, *, timeout):
            self.waits.append(timeout)
            if len(self.waits) == 1:
                raise subprocess.TimeoutExpired(self.args, timeout, output=b'{"status":')
            return receipt, b''
    process = Process()
    assert experiment_tool._communicate(process, bridge.WAIT_SECONDS + 1000) == (receipt, b'')
    assert process.waits == [bridge.WAIT_SECONDS, 1000]


def test_codex_active_repair_and_resume_keep_the_same_bound_tool_registration(monkeypatch):
    monkeypatch.setattr(backends.sys, 'platform', 'linux')
    monkeypatch.setattr(shared_input_views, 'experiment_python_command',
        lambda module: ['python', '-m', module])
    monkeypatch.setattr(shared_input_views, 'experiment_python_environment', lambda: {})
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=dict(workspace='workspace-write', network=False),
        max_seconds=7200, execution_config=dict(configuration=dict(max_seconds=8000, collection_seconds=300))))
    assert backend.experiment_tool() == dict(server='scid_experiment', tool='exp', shell_tool='shell')
    args = ['codex', 'exec', '-']
    active = backend.experiment_tool_path(args, '/managed-path', launcher=Path('/task/work/.task-bin/exp'))
    repair = backend.output_repair_experiment_tool(args)
    registrations = []
    for argv in (active, repair):
        definition = next(value for value in argv if value.startswith('mcp_servers.scid_experiment='))
        server = tomllib.loads(definition)['mcp_servers']['scid_experiment']
        registrations.append(server)
        assert server['tool_timeout_sec'] == 8360
        position = server['args'].index('--client-timeout-seconds')
        assert server['args'][position + 1] == '8330'
        assert '--workspace-shell' in server['args']
        assert server['tools'] == dict(exp=dict(approval_mode='approve'), shell=dict(approval_mode='approve'))
        resumed, _ = backend.resume(argv, dict(model='test'), Path('/task'), Path('/pending'),
            Path('/schema'), dict(thread_id='original-thread'))
        assert definition in resumed
        assert backends._CODEX_EXPERIMENT_DIRECT_ONLY in resumed
    assert '--launcher' in registrations[0]['args']
    assert '--output-repair' in registrations[1]['args']


@pytest.mark.parametrize('options', [None, {},
    dict(workspace='read-only', network=False),
    dict(workspace='workspace-write', network=True),
    dict(workspace='danger-full-access', network=False),
])
def test_direct_workspace_shell_requires_declared_supported_native_permissions(monkeypatch, options):
    monkeypatch.setattr(backends.sys, 'platform', 'linux')
    monkeypatch.setattr(shared_input_views, 'experiment_python_command',
        lambda module: ['python', '-m', module])
    monkeypatch.setattr(shared_input_views, 'experiment_python_environment', lambda: {})
    backend = backends.Codex(dict(native_launcher_argv=['codex'], native_options=options))
    assert backend.experiment_tool() == dict(server='scid_experiment', tool='exp')
    for argv in (backend.experiment_tool_path(['codex', 'exec', '-'], '/managed-path',
            launcher=Path('/task/work/.task-bin/exp')),
            backend.output_repair_experiment_tool(['codex', 'exec', '-'])):
        definition = next(value for value in argv if value.startswith('mcp_servers.scid_experiment='))
        server = tomllib.loads(definition)['mcp_servers']['scid_experiment']
        assert '--workspace-shell' not in server['args']
        assert server['tools'] == dict(exp=dict(approval_mode='approve'))


def test_output_repair_can_retain_legacy_exp_only_inventory(monkeypatch):
    monkeypatch.setattr(backends.sys, 'platform', 'linux')
    monkeypatch.setattr(shared_input_views, 'experiment_python_command',
        lambda module: ['python', '-m', module])
    monkeypatch.setattr(shared_input_views, 'experiment_python_environment', lambda: {})
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=dict(workspace='workspace-write', network=False)))
    assert backend.experiment_tool()['shell_tool'] == 'shell'
    argv = backend.output_repair_experiment_tool(['codex', 'exec', '-'], workspace_shell=False)
    definition = next(value for value in argv if value.startswith('mcp_servers.scid_experiment='))
    server = tomllib.loads(definition)['mcp_servers']['scid_experiment']
    assert '--output-repair' in server['args']
    assert '--workspace-shell' not in server['args']
    assert server['tools'] == dict(exp=dict(approval_mode='approve'))
    resumed, _ = backend.resume(argv, dict(model='test'), Path('/task'), Path('/pending'),
        Path('/schema'), dict(thread_id='legacy-original-thread'))
    assert definition in resumed


def test_output_repair_lists_identical_tool_and_refuses_calls_without_client(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Output repair cannot start an experiment client')
    monkeypatch.setattr(experiment_tool.subprocess,'Popen',forbidden)
    messages=[dict(jsonrpc='2.0',id=1,method='tools/list')]
    messages.extend(dict(jsonrpc='2.0',id=index,method='tools/call',
        params=dict(name='exp',arguments=dict(arguments=arguments)))
        for index,arguments in enumerate((['run'],['compile'],['query','--call-id','original']),2))
    messages.append(dict(jsonrpc='2.0',id=5,method='tools/call',params={}))
    encoded=b''.join((json.dumps(row)+'\n').encode() for row in messages)
    active=BytesIO();repair=BytesIO()
    experiment_tool.serve(None,BytesIO((json.dumps(messages[0])+'\n').encode()),active)
    experiment_tool.serve(None,BytesIO(encoded),repair,output_repair=True)
    replies=[json.loads(row) for row in repair.getvalue().splitlines()]
    assert replies[0]==json.loads(active.getvalue())
    assert replies[0]['result']['tools']==[experiment_tool.TOOL]
    bodies=[json.loads(row['result']['content'][0]['text']) for row in replies[1:]]
    assert all(row['result']['isError'] for row in replies[1:])
    assert [row['id'] for row in replies]==[message['id'] for message in messages]
    for body in bodies:
        assert body['status']=='known_not_started' and body['reason']=='output_repair_only'


@pytest.mark.parametrize('mode,definition', [
    ('review', experiment_tool.REVIEW_PROBE_TOOL), ('extract', experiment_tool.EXTRACT_PROBE_TOOL),
])
def test_codex_probe_repair_lists_original_definition_and_refuses_all_calls(monkeypatch, mode, definition):
    monkeypatch.setattr(backends.sys, 'platform', 'linux')
    monkeypatch.setattr(shared_input_views, 'experiment_python_command', lambda module: ['python', '-m', module])
    monkeypatch.setattr(shared_input_views, 'experiment_python_environment', lambda: {})
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen',
        lambda *a, **kw: pytest.fail('Output repair started an execution client'))
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=dict(workspace='workspace-write', network=False)))
    assert backend.experiment_tool()['shell_tool'] == 'shell'
    probe = {mode + '_probe': True}
    initial = backend.experiment_tool_path(['codex', 'exec', '-'], '/managed-path',
        launcher='/task/work/.task-bin/exp', **probe)
    repair = backend.output_repair_experiment_tool(['codex', 'exec', '-'], **probe)
    resumed, _ = backend.resume(repair, dict(model='test'), Path('/task'), Path('/pending'),
        Path('/schema'), dict(thread_id='original-thread'))

    def server(argv):
        config = next(value for value in argv if value.startswith('mcp_servers.scid_experiment='))
        return tomllib.loads(config)['mcp_servers']['scid_experiment']

    original, retained = server(initial), server(resumed)
    assert original['tools'] == retained['tools'] == dict(exp=dict(approval_mode='approve'))
    assert f'--{mode}-probe-only' in original['args'] and f'--{mode}-probe-only' in retained['args']
    assert '--workspace-shell' not in retained['args'] and '--launcher' not in retained['args']
    assert '--output-repair' in retained['args']

    request = dict(jsonrpc='2.0', id=1, method='tools/list')
    messages = [request]
    for index, args in enumerate((['help', 'run'], ['query', '--call-id', 'original'],
            ['run', '--probe', '--script', 'code/check.py'], ['run'], ['register']), 2):
        messages.append(dict(jsonrpc='2.0', id=index, method='tools/call',
            params=dict(name='exp', arguments=dict(arguments=args))))
    messages.append(dict(jsonrpc='2.0', id=7, method='tools/call', params=dict(name='shell')))
    original_reply, repair_reply = BytesIO(), BytesIO()
    experiment_tool.serve(None, BytesIO((json.dumps(request) + '\n').encode()), original_reply, **probe)
    monkeypatch.setattr(sys, 'argv', retained['args'][1:])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=BytesIO(
        ''.join(json.dumps(row) + '\n' for row in messages).encode())))
    monkeypatch.setattr(sys, 'stdout', SimpleNamespace(buffer=repair_reply))
    experiment_tool.main()
    replies = [json.loads(row) for row in repair_reply.getvalue().splitlines()]
    assert len(replies) == len(messages)
    assert replies[0] == json.loads(original_reply.getvalue())
    assert replies[0]['result']['tools'] == [definition]
    for reply in replies[1:]:
        assert reply['result']['isError']
        body = json.loads(reply['result']['content'][0]['text'])
        assert (body['status'], body['reason']) == ('known_not_started', 'output_repair_no_execution')


@pytest.mark.parametrize('flags', [
    ['--review-probe-only', '--extract-probe-only'],
    ['--review-probe-only', '--workspace-shell'],
    ['--extract-probe-only', '--workspace-shell'],
])
def test_output_repair_cli_rejects_incompatible_probe_modes(monkeypatch, flags):
    monkeypatch.setattr(sys, 'argv', ['experiment_tool', '--output-repair', *flags])
    with pytest.raises(SystemExit, match='2'):
        experiment_tool.main()


@pytest.mark.process_e2e
def test_output_repair_stdio_needs_no_launcher(tmp_path):
    messages=[dict(jsonrpc='2.0',id=1,method='tools/list'),dict(jsonrpc='2.0',id=2,
        method='tools/call',params=dict(name='exp',arguments=dict(arguments=['run'])))]
    completed=subprocess.run([sys.executable,'-m','scidiscovery.research_loop.experiment_tool','--output-repair'],
        cwd=tmp_path,input=''.join(json.dumps(row)+'\n' for row in messages),
        text=True,capture_output=True,check=True,timeout=5)
    replies=[json.loads(row) for row in completed.stdout.splitlines()]
    assert replies[0]['result']['tools']==[experiment_tool.TOOL]
    assert json.loads(replies[1]['result']['content'][0]['text'])['status']=='known_not_started'


@pytest.mark.process_e2e
@pytest.mark.parametrize('pending_handoff', [
    dict(action='poll_original', reason='same_turn_wait', same_turn_wait=True),
    dict(action='poll_original', reason='host_wake_unavailable'),
    dict(action='return_control', reason='host_wait_authorized'),
])
def test_experiment_stdio_call_returns_the_bound_commands_terminal_receipt(tmp_path, pending_handoff):
    work = tmp_path / 'task'
    directory = work / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(parents=True)
    launcher = shared_input_views.prepare_experiment_launcher(work, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(directory), '--same-turn-wait'])

    def request(key, method, **params):
        return dict(jsonrpc='2.0', id=key, method=method, params=params)

    argv = ['run', '--script', 'code/check.py', '--', 'spaces ; remain data']
    call_id = 'original-call'
    query = ['query', '--call-id', call_id]

    def reply_to_client():
        deadline = time.monotonic() + 6

        def receive(name):
            path = directory / name
            while not path.exists():
                if time.monotonic() >= deadline:
                    pytest.fail(f'No client request in {name}')
                time.sleep(0.01)
            return json.loads(path.read_bytes())

        submission = receive('submit.json')
        pending = dict(status='running', call_id=call_id, handoff=dict(pending_handoff, call_id=call_id))
        bridge._publish(directory / 'response.json', bridge._encoded(dict(
            code=0, request=submission, submission_ref=submission['submission_ref'], result=pending)))

        # An original-call query uses its own nonce and leaves the durable slot intact.
        observation = receive('observation-request.json')
        terminal = dict(status='collected', call_id=call_id, handoff=dict(action='consume_terminal', call_id=call_id))
        bridge._publish(directory / 'observation-response.json', bridge._encoded(dict(
            code=0, request=observation, nonce=observation['nonce'], result=terminal)))
        return [submission['arguments'], observation['arguments']]

    requests = [
        request(1, 'initialize', protocolVersion='2025-06-18'),
        request(2, 'tools/list'),
        request(3, 'tools/call', name='exp', arguments=dict(arguments=argv)),
        request(4, 'tools/call', name='exp', arguments=dict(arguments=['bad\x00argument'])),
    ]
    with ThreadPoolExecutor(max_workers=1) as executor:
        host = executor.submit(reply_to_client)
        completed = subprocess.run([sys.executable, '-m', 'scidiscovery.research_loop.experiment_tool',
            '--launcher', str(launcher), '--client-timeout-seconds', '6'],
            cwd=tmp_path, text=True, capture_output=True, check=True,
            input=''.join(json.dumps(item) + '\n' for item in requests), timeout=8)
        assert host.result() == [argv, query]
    assert json.loads((directory / 'submit.json').read_bytes()) == dict(submission_ref='S001', arguments=argv)
    replies = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [reply['id'] for reply in replies] == [1, 2, 3, 4]
    assert replies[1]['result']['tools'][0]['name'] == 'exp'
    assert not replies[2]['result']['isError']
    receipt = json.loads(replies[2]['result']['content'][0]['text'])
    assert receipt['original_submission_ref'] == 'S001'
    assert (receipt['status'], receipt['call_id'], receipt['handoff']['action']) == (
        'collected', call_id, 'consume_terminal')
    assert replies[3]['result']['isError']


@pytest.mark.process_e2e
@pytest.mark.parametrize('failure', ['missing_launcher', 'invalid_receipt', 'timeout'])
def test_experiment_tool_distinguishes_failed_launch_from_unknown_receipt(tmp_path, monkeypatch, failure):
    launcher=tmp_path/'work/.task-bin/exp'
    launcher.parent.mkdir(parents=True)
    if failure=='invalid_receipt':
        launcher.write_text('#!/bin/sh\nprintf "ModuleNotFoundError: private diagnostic\\n" >&2\nexit 7\n')
        launcher.chmod(0o500)
    elif failure=='timeout':
        launcher.write_text('#!/bin/sh\nexec sleep 3\n')
        launcher.chmod(0o500)
        monkeypatch.setattr(experiment_tool,'CLIENT_TIMEOUT_SECONDS',0.1)
    result=experiment_tool._call(launcher,dict(name='exp',arguments=dict(arguments=['run'])))
    assert result['isError']
    body=json.loads(result['content'][0]['text'])
    if failure=='missing_launcher':
        assert body['status']=='known_not_started' and body['reason']=='client_launch_failed'
    elif failure=='invalid_receipt':
        assert body['status']=='unknown' and body['reason']=='invalid_client_receipt'
        assert body['returncode']==7 and body['stderr_type']=='ModuleNotFoundError'
        assert 'private diagnostic' not in result['content'][0]['text']
    else:
        assert body['status']=='unknown' and body['reason']=='client_timeout'


def test_darwin_codex_keeps_task_shell_path_on_resume(monkeypatch):
    monkeypatch.setattr(backends.sys, 'platform', 'darwin')
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=dict(workspace='workspace-write', network=False)))
    assert backend.experiment_tool() is None
    active = backend.experiment_tool_path(['codex', 'exec', '-'], '/managed-path')
    resumed, _ = backend.resume(active, dict(model='test'), Path('/task'), Path('/pending'),
        Path('/schema'), dict(thread_id='original-thread'))
    for argv in (active, resumed):
        assert 'shell_environment_policy.set.PATH="/managed-path"' in argv
        assert not any(arg.startswith('mcp_servers.scid_experiment=') for arg in argv)
