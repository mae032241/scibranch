"""Optional native MCP originals and final consumer; mechanical execution only."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types

import pytest


PLUGIN = Path(__file__).resolve().parents[2] / 'plugins/harbor_execution'
FIXTURE = Path(__file__).with_name('fixtures') / 'task_transport_docker.py'


@pytest.fixture
def transport_module(monkeypatch):
    monkeypatch.syspath_prepend(str(PLUGIN))
    return importlib.import_module('harbor_execution.task_mcp')


@pytest.fixture
def native_module(monkeypatch, transport_module):
    for name in ('harbor', 'harbor.agents', 'harbor.agents.base', 'harbor.environments',
            'harbor.environments.docker', 'harbor.environments.docker.docker'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    class BaseAgent:
        def __init__(self, logs_dir, model_name=None, **kwargs):
            self.extra_env = dict(kwargs.get('extra_env') or {})
    sys.modules['harbor.agents.base'].BaseAgent = BaseAgent
    sys.modules['harbor.environments.docker.docker'].DockerEnvironment = type('DockerEnvironment', (), {})
    name = 'harbor_execution.native_agent'
    monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module(name)


def _binding(tmp_path, *, mode='python', deadline=None):
    value = dict(container_id='a' * 64, user='0', workdir='/app', command_mode=mode,
        container_runner='/tmp/native-codex-instrumentation-r1/' +
            ('shell_command.sh' if mode == 'shell' else 'container_command.py'),
        deadline_epoch=deadline)
    path = tmp_path / 'task-binding.json'
    path.write_text(json.dumps(value))
    return path


def _rpc(module, transport, name, **arguments):
    return module.handle(transport, dict(method='tools/call',
        params=dict(name=name, arguments=arguments)))


def _value(result):
    return json.loads(result['content'][0]['text'])


def _originals(module, transport):
    return [module.call_original(transport.control_root, call_id, transport.binding)
        for call_id in module.registered_calls(transport.control_root)]


def _local_reader(argv, path):
    assert argv[:6] == ['docker', 'exec', '--user', '0', '--workdir', '/']
    reader = argv[7:-2]
    if reader[0] == '/usr/local/bin/python':
        reader[0] = sys.executable
    return [*reader, str(path), argv[-1]]


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode', ['python', 'shell'])
@pytest.mark.parametrize('kind', ['symlink', 'parent-link', 'fifo', 'oversized', 'missing', 'regular'])
def test_task_receipt_checks_type_and_size_before_acceptance(transport_module, tmp_path, mode, kind):
    module = transport_module
    binding = json.loads(_binding(tmp_path, mode=mode).read_text())
    binding['workdir'] = str(tmp_path / 'removed-workspace')
    path = tmp_path / 'receipt.json'
    original = tmp_path / 'different.json'
    original.write_text(json.dumps(dict(call_id='a' * 32)))
    if kind == 'fifo':
        os.mkfifo(path)
    elif kind == 'symlink':
        path.symlink_to(original)
    elif kind == 'parent-link':
        link = tmp_path / 'link'
        link.symlink_to(tmp_path, target_is_directory=True)
        path = link / original.name
    elif kind == 'oversized':
        path.write_bytes(original.read_bytes() + b' ' * module.MAX_RECEIPT)
    elif kind == 'regular':
        path = original
    argv = module.evidence_command(binding, str(path), module.MAX_RECEIPT + 1)
    assert argv[7] == ('/usr/local/bin/python' if mode == 'python' else '/bin/bash')
    env = dict(os.environ, PATH='') if mode == 'python' else None
    result = subprocess.run(_local_reader(argv, path), cwd=argv[5], env=env, capture_output=True, timeout=3)
    if kind == 'oversized':
        assert result.returncode == 0 and len(result.stdout) == module.MAX_RECEIPT + 1
        with pytest.raises(ValueError, match='bound'):
            module.accept_receipt(result.stdout, 'a' * 32)
    elif kind == 'missing':
        assert result.returncode == 44 and not result.stdout
    elif kind == 'regular':
        assert result.returncode == 0 and result.stdout == original.read_bytes()
    else:
        assert result.returncode == 45 and not result.stdout


def test_finish_host_reads_terminal_after_terminate_races_exit(native_module, tmp_path):
    agent = native_module.NativeCodexHarborAgent(logs_dir=tmp_path / 'trial' / 'agent',
        max_seconds=30, max_tokens=None)
    def terminate():
        raise ProcessLookupError
    async def wait():
        agent.guard.returncode = 0
    agent.guard = types.SimpleNamespace(returncode=None, terminate=terminate, wait=wait)
    terminal = dict(cleanup_confirmed=True, reason='exited', returncode=0)
    native_module.atomic_json(agent.root / 'host-terminal.json', terminal)
    assert asyncio.run(agent.finish_host()) == terminal
    assert agent.guard.returncode == 0


def test_mcp_timeout_then_independent_request_and_exact_readonly_query(transport_module, monkeypatch, tmp_path):
    module = transport_module
    binding = _binding(tmp_path, deadline=time.time() + 60)
    binding_bytes = binding.read_bytes()
    transport = module.TaskTransport(binding)
    executions = []
    terminal = {}
    def executor(argv, **kwargs):
        if 'native-read' in argv:
            call_id = Path(argv[-2]).stem[5:]
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(terminal[call_id]).encode(), stderr=b'')
        call_id = argv[argv.index('--call-id') + 1]
        original = module.call_original(tmp_path, call_id, transport.binding)
        executions.append(original['command'])
        terminal[call_id] = dict(call_id=call_id, returncode=7, reason='exited', cleanup_confirmed=True)
        if len(executions) == 1:
            raise subprocess.TimeoutExpired('mechanical original response', kwargs['timeout'])
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(dict(
            returncode=0, cleanup_confirmed=True, reason='exited')).encode(), stderr=b'')
    monkeypatch.setattr(module.subprocess, 'run', executor)
    first = _rpc(module, transport, 'task_exec', command='first-original')
    assert first['isError'] and 'TimeoutExpired' in first['content'][0]['text']
    original = _originals(module, transport)[0]
    original_path = tmp_path / ('task-call-' + original['call_id'] + '.json')
    original_bytes = original_path.read_bytes()
    assert original['call_id'] in first['content'][0]['text']
    assert not (tmp_path / 'task-first-ready.json').exists()
    query = _value(_rpc(module, transport, 'task_call', call_id=original['call_id']))
    assert query['terminal']['returncode'] == 7 and query['receipt_status'] == 'available'
    assert query['logs'] == {'stdout': {'status': 'not_retained'}, 'stderr': {'status': 'not_retained'}}
    assert not (tmp_path / 'task-first-ready.json').exists()  # Query grants no execution readiness.
    assert len(_originals(module, transport)) == 1 and executions == ['first-original']
    second = _rpc(module, transport, 'task_exec', command='different-independent')
    assert not second['isError'] and executions == ['first-original', 'different-independent']
    assert original_path.read_bytes() == original_bytes and binding.read_bytes() == binding_bytes
    assert query['original']['deadline_epoch'] == original['deadline_epoch']
    assert query['original']['timeout_seconds'] == original['timeout_seconds']
    assert set(query['original']).isdisjoint({'container_id', 'user', 'workdir', 'container_runner', 'command_mode'})


@pytest.mark.parametrize('failure', ['malformed', 'read-refusal', 'permission-refusal', 'long-error'])
def test_concrete_failure_keeps_original_and_does_not_block_new_call(transport_module, monkeypatch, tmp_path, failure):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path))
    dispatched = []
    def executor(argv, **kwargs):
        if 'native-read' in argv:
            return types.SimpleNamespace(returncode=13, stdout=b'', stderr=b'Permission denied')
        dispatched.append(argv)
        if len(dispatched) == 1:
            return types.SimpleNamespace(returncode=126 if failure != 'malformed' else 0,
                stdout=b'{malformed', stderr=b'denied ' * 100 if failure == 'long-error' else
                    b'Permission denied' if failure == 'permission-refusal' else b'receipt read refused')
        return types.SimpleNamespace(returncode=0,
            stdout=b'{"returncode":0,"reason":"exited","cleanup_confirmed":true}', stderr=b'')
    monkeypatch.setattr(module.subprocess, 'run', executor)
    first = _rpc(module, transport, 'task_exec', command='original')
    assert first['isError']
    text = first['content'][0]['text']
    original = _originals(module, transport)[0]
    assert original['call_id'] in text and original['receipt'] in text
    assert 'query task_call' in text and 'do not resubmit' in text
    assert ('JSONDecodeError' if failure == 'malformed' else 'exit 126') in text
    if failure == 'permission-refusal':
        assert 'Permission denied' in text
    query = _value(_rpc(module, transport, 'task_call', call_id=original['call_id']))
    assert query['receipt_status'] == 'unavailable' and 'Permission denied' in query['receipt_error']
    assert not _rpc(module, transport, 'task_exec', command='independent')['isError']
    assert len(dispatched) == 2


@pytest.mark.parametrize('phase', ['subreaper', 'selector', 'spawn', 'register'])
def test_container_start_error_retains_original(transport_module, monkeypatch, tmp_path, capsys, phase):
    from harbor_execution import container_command

    transport = transport_module.TaskTransport(_binding(tmp_path))
    dispatched = []
    def fail(*a, **kw):
        raise PermissionError(13, 'denied', '/private/command')

    def executor(argv, **kwargs):
        if 'native-read' in argv:
            path = tmp_path / Path(argv[-2]).name
            return subprocess.CompletedProcess(argv, 0, stdout=path.read_bytes(), stderr=b'')
        args = argv[argv.index(transport.runner):]
        dispatched.append(args[args.index('--command') + 1])
        if len(dispatched) > 1:
            return subprocess.CompletedProcess(argv, 0, stdout=b'{"reason":"exited","returncode":0,"cleanup_confirmed":true}')
        index = args.index('--receipt') + 1
        args[index] = str(tmp_path / Path(args[index]).name)
        monkeypatch.setattr(sys, 'argv', args)
        status = container_command.main()
        captured = capsys.readouterr()
        return subprocess.CompletedProcess(argv, status, stdout=captured.out.encode(), stderr=captured.err.encode())

    closed = []
    signals = []
    def spawn(*args, **kwargs):
        if phase == 'spawn':
            fail()
        assert phase == 'register'
        return child

    if phase == 'selector':
        monkeypatch.setattr(container_command.selectors, 'DefaultSelector', fail)
    elif phase in ('spawn', 'register'):
        monkeypatch.setattr(container_command.selectors, 'DefaultSelector', lambda: types.SimpleNamespace(
            register=fail, close=lambda: closed.append(True)))
    if phase == 'register':
        child = types.SimpleNamespace(stdout=open(os.devnull, 'rb'), stderr=open(os.devnull, 'rb'), poll=lambda: -9)
        monkeypatch.setattr(container_command, 'owned_descendants', lambda: [])
        monkeypatch.setattr(container_command, 'signal_owned', lambda items, number: signals.append(number))
        monkeypatch.setattr(container_command, 'reap_adopted', lambda: True)
    monkeypatch.setattr(subprocess, 'run', executor)
    monkeypatch.setattr(container_command, 'subreaper', fail if phase == 'subreaper' else lambda: None)
    monkeypatch.setattr(container_command.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    failed = _rpc(transport_module, transport, 'task_exec', command='first')
    assert failed['isError'] and not (tmp_path / 'task-first-ready.json').exists()
    call_id = _originals(transport_module, transport)[0]['call_id']
    terminal = _value(_rpc(transport_module, transport, 'task_call', call_id=call_id))['terminal']
    assert closed == ([True] if phase in ('spawn', 'register') else [])
    started = phase == 'register'
    if started:
        message = failed['content'][0]['text']
        assert 'exit 125' in message and 'PermissionError' in message and call_id in message
        assert 'do not resubmit' in message and '/private/command' not in message
        assert child.stdout.closed and child.stderr.closed and signals == [container_command.signal.SIGKILL]
    for value in ([terminal] if started else [_value(failed), terminal]):
        assert value['reason'] == 'supervisor_error' and value['cleanup_confirmed'] is (not started)
        assert value['child_started'] is started and value['returncode'] == (-9 if started else None)
        assert value['error_type'] == 'PermissionError' and value['errno'] == 13 and value['error'] == 'denied'
    assert not _rpc(transport_module, transport, 'task_exec', command='independent')['isError']
    assert dispatched == ['first', 'independent']


def test_query_rejects_foreign_call_and_arbitrary_path_without_transport(transport_module, monkeypatch, tmp_path):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path))
    monkeypatch.setattr(module.subprocess, 'run', lambda *args, **kwargs: pytest.fail('query dispatched execution'))
    for arguments in (dict(call_id='../call'), dict(call_id='f' * 32),
            dict(call_id='a' * 32, path='/arbitrary/path')):
        assert _rpc(module, transport, 'task_call', **arguments)['isError']
    foreign = dict(transport.binding, call_id='b' * 32, container_id='b' * 64,
        receipt='/tmp/native-codex-instrumentation-r1/call-' + 'b' * 32 + '.json')
    (tmp_path / ('task-call-' + 'b' * 32 + '.json')).write_text(json.dumps(foreign))
    assert _rpc(module, transport, 'task_call', call_id='b' * 32)['isError']


def test_shell_known_failure_with_missing_logs_keeps_clean_terminal(transport_module, monkeypatch, tmp_path):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path, mode='shell', deadline=time.time() + 60))
    def executor(argv, **kwargs):
        if 'native-read' in argv:
            if argv[-2].endswith('.raw'):
                return types.SimpleNamespace(returncode=44, stdout=b'', stderr=b'')
            call_id = Path(argv[-2]).stem[5:]
            raw = json.dumps(dict(call_id=call_id, reason='exited', returncode=9, cleanup_confirmed=True)).encode()
            return types.SimpleNamespace(returncode=0, stdout=raw, stderr=b'')
        return types.SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
    monkeypatch.setattr(module.subprocess, 'run', executor)
    result = _rpc(module, transport, 'task_exec', command='known-nonzero')
    value = _value(result)
    assert result['isError'] and value['returncode'] == 9 and value['cleanup_confirmed'] is True
    assert value['logs'] == {'stdout': {'status': 'missing'}, 'stderr': {'status': 'missing'}}
    assert 'error' not in value


@pytest.mark.parametrize('mode,failure', [
    (mode, failure) for mode in ('python', 'shell')
    for failure in ('timeout', 'cancelled', 'unknown', 'transport')
] + [('shell', 'missing-log'), ('shell', 'unavailable-log')])
def test_only_successful_task_exec_publishes_first_ready(
        native_module, transport_module, monkeypatch, tmp_path, mode, failure):
    module = transport_module
    deadline = time.time() + 60
    transport = module.TaskTransport(_binding(tmp_path, mode=mode, deadline=deadline))
    calls = []
    terminals = {}

    def executor(argv, **kwargs):
        if 'native-read' in argv:
            path = Path(argv[-2])
            if path.suffix == '.raw':
                if len(calls) == 1 and path.name == 'stderr.raw':
                    if failure == 'missing-log':
                        return types.SimpleNamespace(returncode=44, stdout=b'', stderr=b'')
                    if failure == 'unavailable-log':
                        return types.SimpleNamespace(returncode=13, stdout=b'', stderr=b'read denied')
                return types.SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
            raw = terminals[path.stem[5:]]
        else:
            call_id = argv[-1]
            calls.append(call_id)
            reason = failure if len(calls) == 1 and failure in ('timeout', 'cancelled', 'unknown') else 'exited'
            raw = json.dumps(dict(call_id=call_id, reason=reason, returncode=0, cleanup_confirmed=True)).encode()
            terminals[call_id] = raw
            if len(calls) == 1 and failure == 'transport':
                return types.SimpleNamespace(returncode=126, stdout=b'', stderr=b'transfer refused')
        return types.SimpleNamespace(returncode=0, stdout=raw, stderr=b'')

    monkeypatch.setattr(module.subprocess, 'run', executor)
    ready = tmp_path / 'task-first-ready.json'
    failed = _rpc(module, transport, 'task_exec', command='original')
    original = _value(failed)
    assert failed['isError'] and original['returncode'] == 0 and original['cleanup_confirmed'] is True
    assert not ready.exists()
    query = _rpc(module, transport, 'task_call', call_id=original['call_id'])
    assert not query['isError'] and _value(query)['terminal'] == json.loads(terminals[original['call_id']])
    assert not ready.exists()
    independent = _rpc(module, transport, 'task_exec', command='independent')
    assert not independent['isError']
    admitted = native_module.first_task_ready(ready, deadline_epoch=deadline)
    assert admitted['call_id'] == _value(independent)['call_id'] != original['call_id']
    assert calls == [original['call_id'], admitted['call_id']]


def test_prelaunch_deadline_is_error_without_process_code_or_dispatch(transport_module, monkeypatch, tmp_path):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path, deadline=time.time() - 1))
    monkeypatch.setattr(module.subprocess, 'run', lambda *args, **kwargs: pytest.fail('expired call dispatched'))
    result = _rpc(module, transport, 'task_exec', command='must-not-start')
    assert result['isError'] and _value(result)['returncode'] is None
    assert _value(result)['reason'] == 'research_deadline' and module.registered_calls(tmp_path) == []


def test_query_schema_approval_and_events_do_not_grant_first_ready(native_module, transport_module, tmp_path):
    module = native_module
    argv = module.native_argv('codex', tmp_path, tmp_path / 'binding.json')
    assert 'mcp_servers.original_task.tools.task_call.approval_mode="approve"' in argv
    transport = transport_module.TaskTransport(_binding(tmp_path))
    tools = transport_module.handle(transport, dict(method='tools/list'))['tools']
    assert {tool['name'] for tool in tools} == {'task_exec', 'task_call'}
    assert tools[1]['annotations']['readOnlyHint'] is True
    event = dict(item=dict(type='mcp_tool_call', server='original_task', tool='task_call',
        error=dict(message=module.APPROVAL_DENIAL)))
    assert module.task_approval_denied(event)
    assert module.first_task_ready(tmp_path / 'absent.json', deadline_epoch=time.time()) is None


@pytest.mark.parametrize('extra_pid', [None, 303], ids=['lstart-drift', 'new-pid'])
def test_reconciliation_compares_bound_container_pids_and_keeps_terminal_receipt(
        native_module, monkeypatch, tmp_path, extra_pid):
    module = native_module
    agent = module.NativeCodexHarborAgent(logs_dir=tmp_path / 'trial' / 'agent',
        max_seconds=30, max_tokens=None)
    agent.binding = json.loads(_binding(tmp_path).read_text())
    call_id = 'a' * 32
    receipt = module.CONTAINER_ROOT + '/call-' + call_id + '.json'
    terminal = dict(call_id=call_id, returncode=0, reason='exited', cleanup_confirmed=True)
    monkeypatch.setattr(module, 'registered_calls', lambda root: [call_id])
    monkeypatch.setattr(module, 'call_original', lambda root, original_id, binding: dict(receipt=receipt))
    observations = [
        b'PID STARTED\n101 Fri Nov 20 10:00:00 2026\n202 Fri Nov 20 10:00:01 2026\n',
        b'PID STARTED\n101 Fri Nov 20 10:00:02 2026\n202 Fri Nov 20 10:00:19 2026\n',
    ]
    if extra_pid is not None:
        observations[1] += f'{extra_pid} Fri Nov 20 10:00:20 2026\n'.encode()
    async def command(argv, **kwargs):
        if argv[:2] == ['docker', 'top']:
            assert argv == ['docker', 'top', agent.binding['container_id'], '-eo', 'pid,lstart']
            return observations.pop(0)
        assert argv[:8] == ['docker', 'exec', '--user', '0', '--workdir', '/',
                            agent.binding['container_id'], '/usr/local/bin/python']
        assert argv[-3:] == ['native-read', receipt, str(module.MAX_RECEIPT + 1)]
        return json.dumps(terminal).encode()
    monkeypatch.setattr(module, 'command', command)
    async def run():
        agent.task_process_baseline = await agent.task_processes()
        if extra_pid is None:
            await agent.reconcile_task_command()
        else:
            with pytest.raises(RuntimeError, match='independently observed additional active processes'):
                await agent.reconcile_task_command()
    asyncio.run(run())
    reconciliation = json.loads((agent.root / 'task-command-reconciliation.json').read_text())
    assert reconciliation['calls'] == [dict(call_id=call_id, receipt=receipt,
        receipt_status='available', terminal=terminal)]
    assert reconciliation['processes'][0]['started'] == 'Fri Nov 20 10:00:02 2026'
    assert reconciliation['processes'][1]['started'] == 'Fri Nov 20 10:00:19 2026'
    assert [item['pid'] for item in reconciliation['additional_processes']] == (
        [] if extra_pid is None else [extra_pid])
    assert reconciliation.get('cleanup_confirmed', False) is (extra_pid is None)


@pytest.mark.parametrize('reason,code,truncated,accepted', [
    ('supervisor_error', None, False, False), ('supervisor_error', -9, False, False),
    ('exited', 7, False, False), ('log_limit', 7, True, False),
    ('exited', 0, True, False), ('deadline', None, False, False),
    ('deadline', -15, False, True), ('exited', 0, False, True),
])
def test_native_terminal_before_grading(native_module, tmp_path, monkeypatch, reason, code, truncated, accepted):
    agent = native_module.NativeCodexHarborAgent(logs_dir=tmp_path / 'trial' / 'agent',
        max_seconds=30, max_tokens=None)
    agent.binding = {}
    context = types.SimpleNamespace()
    events = []

    async def launch(*args, **kwargs):
        events.append('launch')
        failure = {}
        if reason == 'supervisor_error':
            kwargs['stderr'].write(b'private traceback')
            failure = dict(error_type='PermissionError', errno=13, child_started=code is not None)
        native_module.atomic_json(agent.root / 'host-terminal.json', dict(
            cleanup_confirmed=code != -9, reason=reason, returncode=code, log_truncated=truncated, **failure))
        async def wait():
            return 124 if reason != 'exited' or truncated else code
        return types.SimpleNamespace(returncode=await wait(), wait=wait)

    async def freeze():
        events.append('freeze')

    async def reconcile():
        events.append('reconcile')
        return dict(calls=[], cleanup_basis='container_process_observation')

    monkeypatch.setattr(native_module.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(native_module, 'first_task_ready', lambda *a, **kw: dict(call_id='a' * 32))
    monkeypatch.setattr(agent, 'freeze_container', freeze)
    monkeypatch.setattr(agent, 'reconcile_task_command', reconcile)
    if accepted:
        asyncio.run(agent.run('mechanical transport only', object(), context))
        assert context.metadata['native_completion_reason'] == reason
        assert events == ['launch', 'reconcile']
    else:
        expected = (f'PermissionError, errno 13, child started {code is not None}, cleanup confirmed {code != -9}'
            if reason == 'supervisor_error' else f'reason {reason}, exit code {code}')
        with pytest.raises(RuntimeError, match=expected):
            asyncio.run(agent.run('mechanical transport only', object(), context))
        if reason == 'supervisor_error':
            assert (agent.root / 'guard.stderr').read_bytes() == b'private traceback'
        assert not hasattr(context, 'metadata')
        assert events == ['launch', 'freeze']


@pytest.mark.process_e2e
@pytest.mark.parametrize('first_state', ['missing', 'active', 'clean', 'clean-active'])
def test_real_stdio_two_calls_reach_native_final_consumer(native_module, monkeypatch, tmp_path, first_state):
    """Real native guard -> mechanical CLI -> real MCP -> mechanical Docker -> final consumer."""
    module = native_module
    bin_path = tmp_path / 'bin'
    bin_path.mkdir()
    for name in ('docker', 'codex'):
        target = bin_path / name
        target.write_bytes(FIXTURE.read_bytes())
        target.chmod(0o700)
    (tmp_path / 'evidence').mkdir()
    monkeypatch.setenv('PATH', str(bin_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('TASK_TRANSPORT_FIXTURE_ROOT', str(tmp_path))
    monkeypatch.setenv('TASK_TRANSPORT_FIRST_STATE', first_state)
    agent = module.NativeCodexHarborAgent(logs_dir=tmp_path / 'trial' / 'agent',
        max_seconds=30, max_tokens=None, codex_command=str(bin_path / 'codex'))
    (tmp_path / 'native-root').symlink_to(agent.root, target_is_directory=True)
    agent.workspace = tmp_path / 'host-scratch'
    agent.workspace.mkdir()
    binding = json.loads(_binding(tmp_path).read_text())
    binding.pop('deadline_epoch')
    agent.binding = binding
    async def run():
        # The same independent observer is used by setup before scientific calls.
        agent.task_process_baseline = await agent.task_processes()
        context = types.SimpleNamespace()
        if first_state in ('active', 'clean-active'):
            with pytest.raises(RuntimeError, match='independently observed additional active processes'):
                await agent.run('mechanical transport only', object(), context)
        else:
            await agent.run('mechanical transport only', object(), context)
        return context
    context = asyncio.run(run())
    transcript = json.loads((tmp_path / 'transcript.json').read_text())
    assert transcript[0]['result']['isError'] and 'TimeoutExpired' in transcript[0]['result']['content'][0]['text']
    assert not transcript[1]['result']['isError']
    first = json.loads((tmp_path / 'first-original.json').read_text())
    assert (agent.root / ('task-call-' + first['call_id'] + '.json')).read_bytes() == (tmp_path / 'first-original.json').read_bytes()
    query = _value(transcript[2]['result'])
    assert query['call_id'] == first['call_id']
    assert query['original'] == {key: first[key] for key in query['original']}
    assert 'container_id' not in query['original'] and 'user' not in query['original']
    assert query['logs']['stdout']['status'] == 'not_retained'
    executions = [json.loads(line) for line in (tmp_path / 'executions.jsonl').read_text().splitlines()]
    assert [call['command'] for call in executions] == ['transport-timeout', 'independent-success']
    assert json.loads((agent.root / 'task-first-ready.json').read_text())['call_id'] == executions[1]['call_id']
    reconciliation = json.loads((agent.root / 'task-command-reconciliation.json').read_text())
    assert {call['call_id'] for call in reconciliation['calls']} == {call['call_id'] for call in executions}
    original_observed = next(call for call in reconciliation['calls'] if call['call_id'] == first['call_id'])
    if first_state in ('active', 'clean-active'):
        if first_state == 'clean-active':
            assert original_observed['terminal']['cleanup_confirmed'] is True
        assert reconciliation['additional_processes'] and not reconciliation.get('cleanup_confirmed')
        assert (tmp_path / 'container-stopped').exists()  # Existing failure cleanup, never false success.
    else:
        assert reconciliation['cleanup_confirmed'] is True
        assert not (tmp_path / 'container-stopped').exists()  # Harbor retains its live verifier container.
        assert set(context.metadata['task_call_ids']) == {call['call_id'] for call in executions}
        if first_state == 'clean':
            assert original_observed['terminal']['returncode'] == 7
            assert reconciliation['cleanup_basis'] == 'container_process_observation'
        else:
            assert original_observed['receipt_status'] == 'unavailable'
            assert reconciliation['cleanup_basis'] == 'container_process_observation'


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux task runners')
@pytest.mark.parametrize('mode', ['python', 'shell'])
@pytest.mark.parametrize('code', [7, 124])
def test_local_runner_first_ready_requires_independent_success(
        native_module, transport_module, tmp_path, monkeypatch, mode, code):
    deadline = time.time() + 60
    transport = transport_module.TaskTransport(_binding(tmp_path, mode=mode, deadline=deadline))
    ready = tmp_path / 'task-first-ready.json'
    run = subprocess.run
    if mode == 'shell':
        startup = tmp_path / 'startup'
        startup.write_text('set -e\nprintf startup\n')
        monkeypatch.setenv('BASH_ENV', str(startup))
    # Replace only the Docker transport. Execute each shipped command runner
    # in a separate process and read its own receipt and logs.
    def local(argv, **kwargs):
        if 'native-read' in argv:
            path = tmp_path / Path(argv[-2]).relative_to(native_module.CONTAINER_ROOT)
            return run(_local_reader(argv, path), cwd=argv[5], **kwargs)
        args = argv[argv.index(transport.runner) + 1:]
        receipt = -2 if mode == 'shell' else args.index('--receipt') + 1
        args[receipt] = str(tmp_path / Path(args[receipt]).name)
        command = argv[argv.index('/bin/bash'):argv.index(transport.runner)] if mode == 'shell' else [sys.executable, '-B']
        return run([*command, str(PLUGIN / 'harbor_execution' / Path(transport.runner).name), *args],
            cwd=tmp_path, **kwargs)
    monkeypatch.setattr(subprocess, 'run', local)
    failed = _rpc(transport_module, transport, 'task_exec', command=f'exit {code}')
    assert failed['isError'] and _value(failed)['returncode'] == code and not ready.exists()
    assert _value(failed)['reason'] == 'exited'
    queried = _rpc(transport_module, transport, 'task_call', call_id=_value(failed)['call_id'])
    assert _value(queried)['terminal']['returncode'] == code
    success = _rpc(transport_module, transport, 'task_exec', command='printf ready')
    assert not success['isError'] and _value(success)['stdout'] == ('startupready' if mode == 'shell' else 'ready')
    assert native_module.first_task_ready(ready, deadline_epoch=deadline)['call_id'] == _value(success)['call_id']


@pytest.mark.process_e2e
@pytest.mark.parametrize('linked', [False, True])
def test_shell_publish_rejects_receipt_directory(tmp_path, linked):
    shell = PLUGIN / 'harbor_execution' / 'shell_command.sh'
    receipt = tmp_path / 'call.json'
    if linked:
        target = tmp_path / 'other'
        target.mkdir()
        receipt.symlink_to(target, target_is_directory=True)
    else:
        receipt.mkdir()
    result = subprocess.run(['/bin/bash', '-p', str(shell), 'true', '1', '0',
        str(receipt), 'a' * 32], capture_output=True, timeout=5)
    assert result.returncode == 2 and b'receipt' in result.stderr
    assert not list(receipt.iterdir())


@pytest.mark.process_e2e
def test_local_shell_and_python_deadline_before_launch_have_no_exitcode(transport_module, tmp_path):
    shell = PLUGIN / 'harbor_execution' / 'shell_command.sh'
    receipt = tmp_path / 'shell-call.json'
    marker = tmp_path / 'must-not-exist'
    result = subprocess.run(['/bin/bash', str(shell), 'touch ' + str(marker), '.01',
        str(int(time.time()) - 10), str(receipt), 'a' * 32], capture_output=True, timeout=5)
    assert result.returncode == 0 and not marker.exists()
    terminal = json.loads(receipt.read_text())
    assert terminal['reason'] == 'deadline' and terminal['returncode'] is None
    python = PLUGIN / 'harbor_execution' / 'container_command.py'
    python_receipt = tmp_path / 'python-call.json'
    result = subprocess.run([sys.executable, '-B', str(python), '--deadline-epoch', str(time.time() - 10),
        '--timeout-seconds', '.01', '--command', 'touch ' + str(marker), '--receipt', str(python_receipt),
        '--call-id', 'b' * 32], capture_output=True, timeout=5)
    assert result.returncode == 0 and not marker.exists()
    terminal = json.loads(python_receipt.read_text())
    assert terminal['reason'] == 'deadline' and terminal['returncode'] is None


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode', ['shell', 'python'])
def test_local_postlaunch_timeout_retains_actual_native_exitcode(transport_module, tmp_path, mode):
    receipt = tmp_path / (mode + '.json')
    if mode == 'shell':
        argv = ['/bin/bash', str(PLUGIN / 'harbor_execution' / 'shell_command.sh'),
            'sleep 3', '.05', str(int(time.time()) + 10), str(receipt), 'a' * 32]
    else:
        argv = [sys.executable, '-B', str(PLUGIN / 'harbor_execution' / 'container_command.py'),
            '--timeout-seconds', '.05', '--command', 'sleep 3', '--receipt', str(receipt), '--call-id', 'b' * 32]
    result = subprocess.run(argv, capture_output=True, timeout=8)
    assert result.returncode == 0
    terminal = json.loads(receipt.read_text())
    assert terminal['reason'] == 'timeout'
    assert terminal['returncode'] == (124 if mode == 'shell' else -15)
    assert terminal['cleanup_confirmed'] is True


@pytest.mark.parametrize('command', ['\\\n' * (32 * 1024), '\x01' * (64 * 1024)], ids=['newline-backslash', 'json-six-byte-escape'])
def test_maximum_accepted_command_original_remains_queryable(transport_module, monkeypatch, tmp_path, command):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path))
    def executor(argv, **kwargs):
        if 'native-read' in argv:
            return types.SimpleNamespace(returncode=44, stdout=b'', stderr=b'')
        return types.SimpleNamespace(returncode=0,
            stdout=b'{"returncode":0,"reason":"exited","cleanup_confirmed":true}', stderr=b'')
    monkeypatch.setattr(module.subprocess, 'run', executor)
    assert len(command.encode()) == module.MAX_COMMAND
    result = _rpc(module, transport, 'task_exec', command=command)
    assert not result['isError']
    call_id = _value(result)['call_id']
    original_path = tmp_path / ('task-call-' + call_id + '.json')
    assert original_path.stat().st_size > module.MAX_COMMAND + 16 * 1024
    query = _value(_rpc(module, transport, 'task_call', call_id=call_id))
    assert query['original']['command'] == command and query['receipt_status'] == 'missing'
    assert module.call_original(tmp_path, call_id, transport.binding)['command'] == command


@pytest.mark.parametrize('native_returncode', [0, 7])
def test_transport_failure_retains_clean_terminal_and_concrete_error(transport_module, monkeypatch, tmp_path, native_returncode):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path))
    def executor(argv, **kwargs):
        if 'native-read' in argv:
            call_id = Path(argv[-2]).stem[5:]
            terminal = dict(call_id=call_id, reason='exited', returncode=native_returncode, cleanup_confirmed=True)
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(terminal).encode(), stderr=b'')
        return types.SimpleNamespace(returncode=126, stdout=b'', stderr=b'response transfer refused')
    monkeypatch.setattr(module.subprocess, 'run', executor)
    result = _rpc(module, transport, 'task_exec', command='known-terminal')
    value = _value(result)
    assert result['isError'] and value['returncode'] == native_returncode
    assert value['cleanup_confirmed'] is True and value['reason'] == 'exited'
    assert value['transport_returncode'] == 126 and value['output_complete'] is False
    assert 'response transfer refused' in value['transport_error']
    assert not (tmp_path / 'task-first-ready.json').exists()
    assert value['call_id'] in {original['call_id'] for original in _originals(module, transport)}


@pytest.mark.parametrize('operation', ['query-missing', 'query-permission', 'execute-permission'])
def test_original_file_errors_hide_host_path_and_preserve_concrete_type(transport_module, monkeypatch, tmp_path, operation):
    module = transport_module
    transport = module.TaskTransport(_binding(tmp_path))
    monkeypatch.setattr(module.subprocess, 'run', lambda *args, **kwargs: pytest.fail('file refusal dispatched execution'))
    if operation != 'query-missing':
        original_open = Path.open
        def denied(path, *args, **kwargs):
            if path.name.startswith('task-call-'):
                raise PermissionError(13, 'Permission denied', str(path))
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied)
    result = (_rpc(module, transport, 'task_exec', command='must-not-launch')
        if operation == 'execute-permission' else _rpc(module, transport, 'task_call', call_id='a' * 32))
    assert result['isError']
    error = result['content'][0]['text']
    assert ('FileNotFoundError' if operation == 'query-missing' else 'PermissionError') in error
    assert str(tmp_path) not in error
    assert transport.container not in error and transport.runner not in error
