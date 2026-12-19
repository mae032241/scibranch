"""Bounded stall detection, single-reset recovery, and metadata timeout parity for Pi."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from scidiscovery.research_loop import (
    budget,
    continuation,
    contracts as c,
    controller,
    execution,
    native,
    native_recovery,
    native_usage,
    pi_backend as pi,
    pi_observation,
    pi_transport,
)
from test_pi_backend_v2 import (
    PROFILE, STAMP, USAGE, adapter, configure_installed_pi_fixture,
    installed_pi_fixture, message, options, require_namespace,
)


def _transport_argv(session_path):
    return [
        '--resource-policy', json.dumps(pi_transport.resource_policy('closed')),
        '--resource-proof', '[]',
        '--', '/installed/pi', '--mode', 'rpc', *pi.RESOURCE_FLAGS,
        '--tools', 'read,bash,edit,write,grep,find,ls',
        '--session', str(session_path), '--session-dir', str(session_path.parent),
        '--provider', 'fixture', '--model', 'exact-model', '--thinking', 'high',
    ]


FAKE_PI_STALL_PEER = r'''import json, os, pathlib, sys, time

mode = os.environ['PI_STALL_MODE']
args = sys.argv[1:]
path = pathlib.Path(args[args.index('--session') + 1])
work = pathlib.Path.cwd()
stamp = '2026-10-01T00:00:00Z'
usage = dict(input=10, output=5, cacheRead=0, cacheWrite=0, totalTokens=15)
final = json.dumps(dict(
    summary='Pi stall recovery fixture',
    scientific_result='Completed cleanly.',
    limitations=['Synthetic test fixture.'],
    implementation_selection=None,
    search_plan=None,
    next_action='wait',
    route_reason='Done',
))

def append(row):
    with path.open('ab') as stream:
        stream.write((json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8'))

def emit(row):
    sys.stdout.write(json.dumps(row, ensure_ascii=False) + '\n')
    sys.stdout.flush()

commands = []
settled = False
for line in sys.stdin:
    cmd = json.loads(line)
    kind = cmd['type']
    commands.append((cmd.get('id'), kind))
    data = None
    if kind == 'get_state':
        if settled and mode == 'delayed_idle_after_settled':
            time.sleep(0.35)
        data = dict(
            isStreaming=False,
            isCompacting=False,
            pendingMessageCount=0,
            sessionFile=str(path),
            sessionId='exact-session',
            model=dict(provider='fixture', id='exact-model', api='fixture'),
            thinkingLevel='high',
        )
    elif kind == 'set_model':
        data = dict(provider='fixture', id='exact-model', api='fixture')
    elif kind == 'set_thinking_level':
        pass
    elif kind == 'get_commands':
        data = dict(commands=[])
        if mode == 'premature_null_settled_with_commands':
            sys.stdout.write(
                json.dumps(dict(type='response', id=cmd['id'], command=kind, success=True, data=data)) + '\n'
                + json.dumps(dict(type='agent_settled', aborted=None)) + '\n'
            )
            sys.stdout.flush()
            continue
    elif kind == 'get_session_stats':
        data = dict(sessionFile=str(path), sessionId='exact-session', contextUsage=dict(tokens=10, contextWindow=100))
    elif kind == 'prompt':
        resumed = path.exists()
        if not resumed:
            append(dict(type='session', version=3, id='exact-session', timestamp=stamp, cwd=str(work)))
            append(dict(type='message', id='user', parentId=None, timestamp=stamp,
                message=dict(role='user', content=cmd['message'], timestamp=0)))
        else:
            append(dict(type='message', id='user-2', parentId='msg', timestamp=stamp,
                message=dict(role='user', content=cmd['message'], timestamp=2)))
        if mode == 'missing_prompt_ack':
            emit(dict(type='agent_start'))
            continue
        data = dict(disposition='started')
    elif kind in {'clear_queue', 'abort_retry'}:
        data = dict(steering=[], followUp=[]) if kind == 'clear_queue' else None
    elif kind == 'abort':
        record = os.environ.get('PI_STALL_COMMAND_LOG')
        if record:
            pathlib.Path(record).write_text(json.dumps(commands))
        emit(dict(type='response', id=cmd['id'], command='abort', success=True))
        if mode in {'graceful_abort', 'delayed_idle_after_settled'}:
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[], stopReason='aborted', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=True))
            settled = True
        elif mode == 'null_aborted_settled':
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[], stopReason='aborted', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=None))
            settled = True
        elif mode == 'length_races_abort':
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[dict(type='text', text='partial')],
                stopReason='length', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=False))
            settled = True
        elif mode == 'complete_races_abort':
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[dict(type='text', text=final)],
                stopReason='stop', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=False))
            settled = True
        elif mode == 'quota_races_abort':
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[], stopReason='error',
                errorMessage='429 {"type":"error","error":{"code":"insufficient_quota"}}', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=False))
            settled = True
        elif mode == 'ignore_abort':
            time.sleep(5)
        continue
    emit(dict(type='response', id=cmd['id'], command=kind, success=True,
        **(dict(data=data) if data is not None else {})))
    if kind == 'prompt':
        emit(dict(type='agent_start'))
        emit(dict(type='turn_start'))
        if mode == 'non_stalled_null_aborted':
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=1, thinkingLevel='high', content=[dict(type='text', text=final)],
                stopReason='stop', usage=usage)
            append(dict(type='message', id='msg', parentId='user', timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=None))
            settled = True
        elif mode == 'retry_then_stall':
            emit(dict(type='auto_retry_start'))
            # Wait for abort_retry + abort
        elif mode == 'open_tool_then_complete':
            emit(dict(type='tool_execution_start', toolCallId='call-1', toolName='bash'))
            time.sleep(0.35)
            emit(dict(type='tool_execution_end', toolCallId='call-1', toolName='bash', isError=False))
            msg_id = 'msg-2' if path.read_text().count('"id": "msg"') else 'msg'
            parent_id = 'user-2' if msg_id == 'msg-2' else 'user'
            msg = dict(role='assistant', api='fixture', provider='fixture', model='exact-model',
                timestamp=3 if msg_id == 'msg-2' else 1, thinkingLevel='high',
                content=[dict(type='text', text=final)], stopReason='stop', usage=usage)
            append(dict(type='message', id=msg_id, parentId=parent_id, timestamp=stamp, message=msg))
            emit(dict(type='message_end', message=msg))
            emit(dict(type='agent_end'))
            emit(dict(type='agent_settled', aborted=False))
            settled = True
    if kind == 'abort_retry' and mode == 'retry_then_stall':
        # Will handle subsequent abort command cleanly
        mode = 'graceful_abort'

record = os.environ.get('PI_STALL_COMMAND_LOG')
if record:
    pathlib.Path(record).write_text(json.dumps(commands))
'''


@pytest.mark.parametrize('value', ['-1', 'nan', 'inf', '-inf', 'abc', True])
def test_pi_stall_setting_rejects_unbounded_intervals_without_launch(tmp_path, monkeypatch, value):
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    events = []
    launched = []

    def fail_popen(*args, **kwargs):
        launched.append((args, kwargs))
        raise AssertionError('Popen must not run on invalid stall interval')

    if isinstance(value, bool):
        rc = pi_transport.run(_transport_argv(session), 'Prompt', events.append,
            popen=fail_popen, stall_seconds=value)
    else:
        monkeypatch.setenv('SCID_NATIVE_STALL_SECONDS', value)
        rc = pi_transport.run(_transport_argv(session), 'Prompt', events.append, popen=fail_popen)
    assert rc == 1 and not launched
    assert events[0] == dict(type='transport.diagnostic', diagnostic=dict(
        phase='launch_or_declaration', code='launch_option_unsupported',
        original_call_state='not_submitted', thread_bound=False, turn_bound=False))
    assert events[1] == dict(type='pi_transport_fault', code='invalid_stall_setting')


def test_pi_stall_monitor_pauses_during_open_tool_and_compaction_and_fails_safe_on_limited_progress():
    monitor = pi_transport.StallMonitor(stall_seconds=10.0, grace_seconds=2.0)
    monitor.start(100.0)
    assert monitor.check(109.9, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    # Open tool suppresses stall even well beyond stall_seconds.
    monitor.observe(dict(type='tool_execution_start', toolCallId='tool-1'), 105.0)
    assert monitor.has_open_work() is True
    assert monitor.check(150.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    monitor.observe(dict(type='tool_execution_end', toolCallId='tool-1', isError=False), 150.0)
    assert monitor.has_open_work() is False
    assert monitor.check(159.9, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    # Compaction suppresses stall too.
    monitor.observe(dict(type='compaction_start'), 155.0)
    assert monitor.check(200.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    monitor.observe(dict(type='compaction_end', aborted=False, result=dict(usage=USAGE)), 200.0)
    assert monitor.check(209.9, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    # Stall triggers after 10s without progress; late events do not extend grace deadline.
    assert monitor.check(210.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'interrupt'
    assert monitor.stalled is True and monitor.stall_requested_at == 210.0
    monitor.observe(dict(type='message_update'), 211.5)
    assert monitor.check(211.9, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'
    assert monitor.check(212.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'abort'

    # Uncertain tool tracking disables stall fail-safely.
    limited = pi_transport.StallMonitor(stall_seconds=10.0, grace_seconds=2.0)
    limited.start(0.0)
    limited.observe(dict(type='tool_execution_start', toolCallId='dup'), 1.0)
    limited.observe(dict(type='tool_execution_start', toolCallId='dup'), 2.0)
    assert limited.progress_limited is True
    assert limited.check(999.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'

    # Explicit zero disables stall detection.
    disabled = pi_transport.StallMonitor(stall_seconds=0.0, grace_seconds=2.0)
    disabled.start(0.0)
    assert disabled.check(9999.0, accepted=True, settled=None, failed=False, closing=False, session_id='s') == 'continue'


def test_pi_transport_rejects_native_spoofed_transport_diagnostic():
    binding = pi_transport.Binding('fixture', 'exact-model', 'high', '/tmp/pi-session.jsonl', 'Prompt')
    binding.prompt_sent = True
    with pytest.raises(pi_transport.TransportFault, match='^invalid_rpc_record$'):
        binding.event(dict(type='transport.diagnostic', diagnostic=dict(
            phase='turn_completion', code='native_turn_stalled',
            original_call_state='terminal', thread_bound=True, turn_bound=True)))


@pytest.mark.parametrize('payload', [
    dict(type='agent_settled', aborted=None),
    dict(type='agent_settled', aborted=0),
])
def test_pi_binding_rejects_non_bool_agent_settled_aborted(payload):
    binding = pi_transport.Binding('fixture', 'exact-model', 'high', '/tmp/pi-session.jsonl', 'Prompt')
    binding.prompt_sent = True
    binding.accepted = True
    with pytest.raises(pi_transport.TransportFault, match='^invalid_settlement_status$'):
        binding.event(payload)
    assert binding.settled is None


def test_pi_backend_projects_valid_transport_diagnostic_and_fails_invalid():
    backend = adapter()
    valid = dict(phase='turn_completion', code='native_turn_stalled',
        original_call_state='terminal', thread_bound=True, turn_bound=True)
    projected = backend.event(dict(type='transport.diagnostic', diagnostic=valid))
    assert projected['transport_diagnostic']['code'] == 'native_turn_stalled'
    assert projected['transport_diagnostic']['original_call_state'] == 'terminal'
    assert projected['transport_diagnostic']['next_action'] == 'inspect_terminal_original'
    invalid = backend.event(dict(type='transport.diagnostic', diagnostic=dict(code='not_a_code')))
    assert invalid['failed'] is True


@pytest.mark.process_e2e
@pytest.mark.parametrize('mode', ['graceful_abort', 'retry_then_stall', 'ignore_abort',
    'complete_races_abort', 'quota_races_abort', 'open_tool_then_complete',
    'null_aborted_settled', 'length_races_abort'])
def test_pi_transport_stall_lifecycle_modes(tmp_path, monkeypatch, mode):
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    cmd_log = tmp_path / 'commands.json'
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', mode)
    monkeypatch.setenv('PI_STALL_COMMAND_LOG', str(cmd_log))

    def fake_popen(child, **kwargs):
        return subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)

    events = []
    rc = pi_transport.run(
        _transport_argv(session), 'Prompt', events.append,
        popen=fake_popen, stall_seconds=0.15, stall_grace_seconds=0.4,
    )
    diagnostics = [e['diagnostic'] for e in events if e.get('type') == 'transport.diagnostic']
    errors = [e for e in events if e.get('type') == 'error']

    if mode in {'graceful_abort', 'retry_then_stall'}:
        assert rc == 1
        assert len(diagnostics) == 1
        assert diagnostics[0] == dict(
            phase='turn_completion', code='native_turn_stalled',
            original_call_state='terminal', thread_bound=True, turn_bound=True)
        assert any((e.get('error') or {}).get('code') == 'native_turn_stalled' for e in errors)
        assert events[-1] == dict(type='agent_settled', aborted=True)
        commands = json.loads(cmd_log.read_text())
        if mode == 'retry_then_stall':
            assert ['stall-abort-retry', 'abort_retry'] in commands
        assert ['stall-abort', 'abort'] in commands
    elif mode == 'ignore_abort':
        assert rc == 1
        assert len(diagnostics) == 1
        assert diagnostics[0] == dict(
            phase='event_stream', code='native_turn_stalled',
            original_call_state='unknown', thread_bound=True, turn_bound=True)
        assert any((e.get('error') or {}).get('code') == 'native_turn_stalled' for e in errors)
        assert not any(e.get('type') == 'agent_settled' for e in events)
    elif mode in {'complete_races_abort', 'open_tool_then_complete'}:
        assert rc == 0
        assert diagnostics == []
        assert errors == []
        assert events[-1] == dict(type='agent_settled', aborted=False)
        if mode == 'open_tool_then_complete':
            commands = json.loads(cmd_log.read_text())
            assert not any(kind == 'abort' for _, kind in commands)
    elif mode in {'quota_races_abort', 'length_races_abort'}:
        assert rc == 1
        assert len(diagnostics) == 1
        assert diagnostics[0] == dict(
            phase='turn_completion', code='native_execution_stopped',
            original_call_state='terminal', thread_bound=True, turn_bound=True)
        assert not any((e.get('error') or {}).get('code') == 'native_turn_stalled' for e in errors)
        assert events[-1] == dict(type='agent_settled', aborted=False)
    elif mode == 'null_aborted_settled':
        assert rc == 1
        assert len(diagnostics) == 1
        assert diagnostics[0] == dict(
            phase='turn_completion', code='terminal_status_unavailable',
            original_call_state='unknown', thread_bound=True, turn_bound=True)
        assert any(e == dict(type='pi_transport_fault', code='invalid_settlement_status') for e in events)
        assert not any((e.get('error') or {}).get('code') == 'native_turn_stalled' for e in errors)
        assert not any(e.get('type') == 'agent_settled' for e in events)




def _run_pi_stall_controller_case(tmp_path, monkeypatch, *, attempt_modes, stall_seconds='0.15', grace_seconds='0.5'):
    require_namespace()
    root = tmp_path / 'instance'
    agent = tmp_path / 'fixture-agent'
    agent.mkdir(mode=0o700)
    (agent / 'auth.json').write_text('{"fixture":"synthetic"}\n')
    counter_path = agent / 'attempt-counter.txt'
    counter_path.write_text('0')
    launcher = tmp_path / 'fake-pi'
    # Include controlled observer startup/inventory when --extension is passed.
    observer_cmd = pi_observation.command_proof('__fixture_extension__')
    peer_body = FAKE_PI_STALL_PEER.replace(
        "    elif kind == 'get_commands':\n        data = dict(commands=[])",
        "    elif kind == 'get_commands':\n"
        "        commands_list = []\n"
        "        if '--extension' in args:\n"
        f"            obs = {observer_cmd!r}\n"
        "            obs['sourceInfo'] = dict(obs['sourceInfo'], path=args[args.index('--extension') + 1])\n"
        "            commands_list.append(obs)\n"
        "        data = dict(commands=commands_list)",
    ).replace(
        "for line in sys.stdin:\n",
        "if '--extension' in args:\n"
        "    ext = pathlib.Path(args[args.index('--extension') + 1])\n"
        "    nonce = ext.name[len('.scid-pi-observation-'):-len('.ts')]\n"
        "    emit(dict(type='extension_ui_request', id='obs-start', method='notify', notifyType='info',\n"
        "        message=json.dumps(dict(type='pi_observer_start', nonce=nonce, path=str(path),\n"
        "            workspace=str(work), session_id='exact-session'))))\n"
        "for line in sys.stdin:\n",
    )
    launcher.write_text(
        f'#!{sys.executable}\n'
        f'import os, pathlib, sys\n'
        f'modes = {list(attempt_modes)!r}\n'
        f'counter = pathlib.Path({str(counter_path)!r})\n'
        f'idx = int(counter.read_text())\n'
        f'counter.write_text(str(idx + 1))\n'
        f'os.environ["PI_STALL_MODE"] = modes[min(idx, len(modes) - 1)]\n'
        + peer_body
    )
    launcher.chmod(0o755)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    monkeypatch.setenv('SCID_NATIVE_STALL_SECONDS', str(stall_seconds))
    monkeypatch.setenv('SCID_NATIVE_STALL_GRACE_SECONDS', str(grace_seconds))

    resume = dict(pi.DEFAULT_RESUME_POLICY, automatic_recovery=native_recovery.policy(dict(
        max_attempts=4, max_retries=4, max_continues=4, initial_backoff_seconds=0,
        max_backoff_seconds=0, max_wait_seconds=0)))
    settings = options(tmp_path, launcher=[str(launcher)], resume_policy=resume,
        experiment_mode='external',
        native_options=dict(workspace='read-only', network=True, web='disabled', subagents=False))
    settings['public_root'].mkdir()
    settings['objective'].write_text('Pi stall single-reset recovery fixture.')
    controller.prepare(**settings)
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'pi_stall_e2e')
    c.build_job(root, 1, 'H', [])

    collector = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from scidiscovery.research_loop import controller\n"
        "root = Path(sys.argv[1])\n"
        "with controller._writer(root), controller._inactive_on_error(root):\n"
        "    result = controller._native_call(root, 1, launch=True)\n"
        "print(json.dumps(result))\n"
    )
    proc = subprocess.run([sys.executable, '-c', collector, str(root)],
        cwd=root.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
    return root, proc


@pytest.mark.process_e2e
def test_pi_stall_end_to_end_single_new_context_reset_succeeds(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['graceful_abort', 'open_tool_then_complete'])
    assert proc.returncode == 0, proc.stderr.decode(errors='replace')
    records = execution.records(root, 1)
    assert len(records) == 2
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['stop_reason'] == 'native_failure_event'
    assert first_outcome['technical_diagnostic']['code'] == 'native_turn_stalled'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'terminal'
    assert 'native_turn_stalled' in first_outcome['native_failure']['codes']
    second_intent = c.read(records[1] / 'native-intent.json')
    assert second_intent['context_mode'] == 'new_context'
    assert second_intent['context_reason'] == 'automatic_turn_stalled'
    assert second_intent['automatic_recovery']['reason'] == 'native_turn_stalled'
    assert c.read(records[1] / 'science-output.json')['scientific_result'] == 'Completed cleanly.'


@pytest.mark.process_e2e
def test_pi_repeated_stall_stops_at_single_context_reset_limit(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['graceful_abort', 'graceful_abort'])
    assert proc.returncode != 0
    records = execution.records(root, 1)
    assert len(records) == 2
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'stop'
    assert decision['reason'] == 'automatic_recovery_context_reset_limit'


@pytest.mark.process_e2e
def test_pi_unresponsive_stall_fails_closed_without_replay(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['ignore_abort'])
    assert proc.returncode != 0
    records = execution.records(root, 1)
    assert len(records) == 1
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['technical_diagnostic']['code'] == 'native_turn_stalled'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'unknown'
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'stop'
    assert decision['reason'] == 'automatic_recovery_original_call_unknown'


@contextmanager
def _stalling_once_http_peer(final):
    requests, errors = [], []
    stop = threading.Event()
    first_hung = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def setup(self): self.request.settimeout(2); super().setup()
        def log_message(self, *args): pass
        def do_POST(self):
            try:
                size = int(self.headers.get('Content-Length', '0'))
                body = json.loads(self.rfile.read(size))
                requests.append(body)
                if len(requests) == 1:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.end_headers()
                    self.wfile.flush()
                    first_hung.set()
                    # Hold the socket open silently until client aborts or test exits.
                    stop.wait(10)
                    return
                chunks = [
                    dict(choices=[dict(index=0, delta=dict(role='assistant', content=final), finish_reason=None)]),
                    dict(choices=[dict(index=0, delta={}, finish_reason='stop')]),
                    dict(choices=[], usage=dict(prompt_tokens=20, completion_tokens=5, total_tokens=25)),
                ]
                wire = b''.join(
                    b'data: ' + json.dumps(dict(
                        id='fixture-' + str(len(requests)), object='chat.completion.chunk',
                        created=1, model='exact-model', **chunk)).encode() + b'\n\n'
                    for chunk in chunks) + b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(wire)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(wire)
                self.wfile.flush()
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                errors.append(type(error).__name__)
                self.close_connection = True

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    server.timeout = 0.05

    def serve():
        while not stop.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield 'http://127.0.0.1:' + str(server.server_port) + '/v1', requests, errors, first_hung
    finally:
        stop.set()
        thread.join(timeout=3)
        server.server_close()


@pytest.mark.process_e2e
def test_installed_pi_hung_provider_stalls_aborts_and_resets_once(tmp_path, monkeypatch, record_property):
    launcher, agent = installed_pi_fixture(tmp_path, monkeypatch, record_property)
    final = json.dumps(dict(
        summary='Installed Pi stall recovery fixture',
        scientific_result='Completed after single new-context stall reset.',
        limitations=['Loopback fixture only.'],
        implementation_selection=None,
        search_plan=None,
        next_action='wait',
        route_reason='Done',
    ))
    root = tmp_path / 'instance'
    monkeypatch.setenv('SCID_NATIVE_STALL_SECONDS', '2.5')
    monkeypatch.setenv('SCID_NATIVE_STALL_GRACE_SECONDS', '5.0')
    with _stalling_once_http_peer(final) as (url, requests, errors, first_hung):
        configure_installed_pi_fixture(agent, url)
        resume = dict(pi.DEFAULT_RESUME_POLICY, automatic_recovery=native_recovery.policy(dict(
            max_attempts=4, max_retries=4, max_continues=4, initial_backoff_seconds=0,
            max_backoff_seconds=0, max_wait_seconds=0)))
        settings = options(tmp_path, launcher=[launcher], resume_policy=resume,
            experiment_mode='external',
            native_options=dict(workspace='read-only', network=True, web='disabled', subagents=False))
        settings['public_root'].mkdir()
        settings['objective'].write_text('Installed Pi real abort stall recovery.')
        controller.prepare(**settings)
        c.write(root / 'host-started.json', budget.clock_stamp())
        budget.transition(root, 'advance', 'installed_pi_stall')
        c.build_job(root, 1, 'H', [])
        collector = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from scidiscovery.research_loop import controller\n"
            "root = Path(sys.argv[1])\n"
            "with controller._writer(root), controller._inactive_on_error(root):\n"
            "    result = controller._native_call(root, 1, launch=True)\n"
            "print(json.dumps(result))\n"
        )
        proc = subprocess.run([sys.executable, '-c', collector, str(root)],
            cwd=root.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
        assert proc.returncode == 0, proc.stderr.decode(errors='replace')
        assert first_hung.is_set() and len(requests) == 2 and errors == []
        records = execution.records(root, 1)
        assert len(records) == 2
        first_outcome = c.read(records[0] / 'native-outcome.json')
        assert first_outcome['technical_diagnostic']['code'] == 'native_turn_stalled'
        assert first_outcome['technical_diagnostic']['original_call_state'] == 'terminal'
        second_intent = c.read(records[1] / 'native-intent.json')
        assert second_intent['context_mode'] == 'new_context'
        assert second_intent['context_reason'] == 'automatic_turn_stalled'
        assert c.read(records[1] / 'science-output.json')['scientific_result'] == (
            'Completed after single new-context stall reset.')


def test_pi_stall_monitor_clears_stale_length_reason_on_new_assistant_message():
    monitor = pi_transport.StallMonitor(stall_seconds=10.0, grace_seconds=2.0)
    monitor.start(0.0)
    monitor.observe(dict(type='message_end', message=dict(role='assistant', stopReason='length')), 1.0)
    assert monitor.last_assistant_stop_reason == 'length'
    monitor.observe(dict(type='message_start', message=dict(role='assistant')), 2.0)
    assert monitor.last_assistant_stop_reason is None


@pytest.mark.process_e2e
def test_pi_null_aborted_settlement_fails_closed_without_second_model_call(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['null_aborted_settled', 'open_tool_then_complete'])
    assert proc.returncode != 0
    records = execution.records(root, 1)
    assert len(records) == 1
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['technical_diagnostic']['code'] == 'terminal_status_unavailable'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'unknown'
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'stop'
    assert decision['reason'] == 'automatic_recovery_original_call_unknown'


@pytest.mark.process_e2e
def test_pi_length_limit_racing_abort_resumes_same_session_without_burning_stall_reset(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['length_races_abort', 'open_tool_then_complete'])
    assert proc.returncode == 0, proc.stderr.decode(errors='replace')
    records = execution.records(root, 1)
    assert len(records) == 2
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['technical_diagnostic']['code'] == 'native_execution_stopped'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'terminal'
    assert 'native_turn_stalled' not in (first_outcome.get('native_failure') or {}).get('codes', [])
    second_intent = c.read(records[1] / 'native-intent.json')
    assert second_intent['continuation_kind'] == 'automatic_recovery'
    assert second_intent.get('context_mode') != 'new_context'
    assert second_intent['session'] == first_outcome['native_identity']['session']
    assert second_intent.get('context_reason') is None
    assert second_intent['automatic_recovery']['action'] == 'continue'
    assert c.read(records[1] / 'science-output.json')['scientific_result'] == 'Completed cleanly.'


@pytest.mark.process_e2e
def test_pi_missing_prompt_ack_times_out_under_handshake_deadline(tmp_path, monkeypatch):
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', 'missing_prompt_ack')
    monkeypatch.setattr(pi_transport, 'HANDSHAKE_SECONDS', 0.25)

    def fake_popen(child, **kwargs):
        return subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)

    events = []
    started = time.monotonic()
    rc = pi_transport.run(
        _transport_argv(session), 'Prompt', events.append,
        popen=fake_popen, stall_seconds=60.0, stall_grace_seconds=5.0,
    )
    elapsed = time.monotonic() - started
    assert rc == 1 and elapsed < 2.0
    assert any(e == dict(type='pi_transport_fault', code='rpc_metadata_or_shutdown_timeout') for e in events)
    diagnostics = [e['diagnostic'] for e in events if e.get('type') == 'transport.diagnostic']
    assert diagnostics == [dict(
        phase='turn_response', code='rpc_response_unavailable',
        original_call_state='unknown', thread_bound=True, turn_bound=False)]


@pytest.mark.process_e2e
def test_pi_missing_prompt_ack_blocks_automatic_resubmission_in_controller(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch, attempt_modes=['missing_prompt_ack', 'open_tool_then_complete'])
    assert proc.returncode != 0
    records = execution.records(root, 1)
    assert len(records) == 1
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['technical_diagnostic']['phase'] == 'turn_response'
    assert first_outcome['technical_diagnostic']['code'] == 'rpc_response_unavailable'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'unknown'
    assert first_outcome['technical_diagnostic']['thread_bound'] is True
    assert first_outcome['technical_diagnostic']['turn_bound'] is False
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'stop'
    assert decision['reason'] == 'automatic_recovery_original_call_unknown'


@pytest.mark.process_e2e
def test_pi_zero_grace_flushes_abort_before_exiting(tmp_path, monkeypatch):
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', 'ignore_abort')

    written_to_stdin = bytearray()
    real_write = pi_transport.os.write
    child_stdin_fd = []

    def tracking_write(fd, data):
        if child_stdin_fd and fd == child_stdin_fd[0]:
            written_to_stdin.extend(data)
        return real_write(fd, data)

    def fake_popen(child, **kwargs):
        proc = subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)
        child_stdin_fd.append(proc.stdin.fileno())
        return proc

    monkeypatch.setattr(pi_transport.os, 'write', tracking_write)
    events = []
    rc = pi_transport.run(
        _transport_argv(session), 'Prompt', events.append,
        popen=fake_popen, stall_seconds=0.15, stall_grace_seconds=0.0,
    )
    assert rc == 1
    sent = [json.loads(line) for line in written_to_stdin.decode('utf-8').splitlines() if line]
    assert dict(id='stall-abort', type='abort') in sent


@pytest.mark.process_e2e
def test_pi_delayed_idle_after_settled_does_not_busy_spin_select_zero(tmp_path, monkeypatch):
    import selectors
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', 'delayed_idle_after_settled')

    zero_timeouts = []
    real_selector_cls = selectors.DefaultSelector

    class RecordingSelector(real_selector_cls):
        def select(self, timeout=None):
            if timeout == 0:
                zero_timeouts.append(timeout)
            return super().select(timeout)

    monkeypatch.setattr(pi_transport.selectors, 'DefaultSelector', RecordingSelector)

    def fake_popen(child, **kwargs):
        return subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)

    events = []
    rc = pi_transport.run(
        _transport_argv(session), 'Prompt', events.append,
        popen=fake_popen, stall_seconds=0.15, stall_grace_seconds=0.1,
    )
    assert rc == 1
    assert len(zero_timeouts) <= 1, f'busy-spun with select(0.0) {len(zero_timeouts)} times'
    diagnostics = [e['diagnostic'] for e in events if e.get('type') == 'transport.diagnostic']
    assert diagnostics == [dict(
        phase='turn_completion', code='native_turn_stalled',
        original_call_state='terminal', thread_bound=True, turn_bound=True)]


@pytest.mark.process_e2e
def test_pi_non_stalled_null_aborted_settlement_fails_closed_without_retry(tmp_path, monkeypatch):
    root, proc = _run_pi_stall_controller_case(
        tmp_path, monkeypatch,
        attempt_modes=['non_stalled_null_aborted', 'open_tool_then_complete'],
        stall_seconds='0',
    )
    assert proc.returncode != 0
    records = execution.records(root, 1)
    assert len(records) == 1
    first_outcome = c.read(records[0] / 'native-outcome.json')
    assert first_outcome['technical_diagnostic']['phase'] == 'turn_completion'
    assert first_outcome['technical_diagnostic']['code'] == 'terminal_status_unavailable'
    assert first_outcome['technical_diagnostic']['original_call_state'] == 'unknown'
    decision = continuation.automatic_decision(root, 1)
    assert decision['action'] == 'stop'
    assert decision['reason'] == 'automatic_recovery_original_call_unknown'


@pytest.mark.process_e2e
def test_pi_recheck_prefix_failure_reports_not_submitted_with_zero_prompt_bytes(tmp_path, monkeypatch):
    from scidiscovery.research_loop import pi_sessions
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    home = tmp_path / 'home'
    session_path = home / 'sessions' / 'pi-session.jsonl'
    session_path.parent.mkdir(parents=True)
    header = dict(type='session', version=3, id='exact-session', timestamp=STAMP, cwd=str(tmp_path))
    session_path.write_text(json.dumps(header) + '\n')
    resume_proof = dict(
        backend='pi', home=str(home), workspace=str(tmp_path), path=str(session_path),
        thread_id='exact-session', profile=dict(PROFILE),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', 'open_tool_then_complete')

    def fail_recheck(original, *, phase='prelaunch'):
        raise OSError('injected prefix read failure')

    monkeypatch.setattr(pi_sessions, 'recheck_prefix', fail_recheck)

    written_to_stdin = bytearray()
    real_write = pi_transport.os.write
    child_stdin_fd = []

    def tracking_write(fd, data):
        if child_stdin_fd and fd == child_stdin_fd[0]:
            written_to_stdin.extend(data)
        return real_write(fd, data)

    def fake_popen(child, **kwargs):
        proc = subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)
        child_stdin_fd.append(proc.stdin.fileno())
        return proc

    monkeypatch.setattr(pi_transport.os, 'write', tracking_write)
    argv = [
        '--resource-policy', json.dumps(pi_transport.resource_policy('closed')),
        '--resource-proof', '[]',
        '--resume-proof', json.dumps(resume_proof),
        '--', '/installed/pi', '--mode', 'rpc', *pi.RESOURCE_FLAGS,
        '--tools', 'read,bash,edit,write,grep,find,ls',
        '--session', str(session_path), '--session-dir', str(session_path.parent),
        '--provider', 'fixture', '--model', 'exact-model', '--thinking', 'high',
    ]
    events = []
    rc = pi_transport.run(argv, 'Prompt that must never be written', events.append, popen=fake_popen)
    assert rc == 1
    sent = [json.loads(line) for line in written_to_stdin.decode('utf-8').splitlines() if line]
    assert not any(cmd.get('type') == 'prompt' for cmd in sent)
    diagnostics = [e['diagnostic'] for e in events if e.get('type') == 'transport.diagnostic']
    assert diagnostics == [dict(
        phase='rpc_response', code='native_io_error',
        original_call_state='not_submitted', thread_bound=True, turn_bound=False)]


@pytest.mark.process_e2e
def test_pi_premature_null_settled_before_prompt_write_reports_not_submitted(tmp_path, monkeypatch):
    peer = tmp_path / 'fake_pi.py'
    peer.write_text(FAKE_PI_STALL_PEER)
    session = tmp_path / 'sessions' / 'pi-session.jsonl'
    session.parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PI_STALL_MODE', 'premature_null_settled_with_commands')

    written_to_stdin = bytearray()
    real_write = pi_transport.os.write
    child_stdin_fd = []

    def tracking_write(fd, data):
        if child_stdin_fd and fd == child_stdin_fd[0]:
            written_to_stdin.extend(data)
        return real_write(fd, data)

    def fake_popen(child, **kwargs):
        proc = subprocess.Popen([sys.executable, str(peer), *child[1:]], **kwargs)
        child_stdin_fd.append(proc.stdin.fileno())
        return proc

    monkeypatch.setattr(pi_transport.os, 'write', tracking_write)
    events = []
    rc = pi_transport.run(_transport_argv(session), 'Prompt never written', events.append, popen=fake_popen)
    assert rc == 1
    sent = [json.loads(line) for line in written_to_stdin.decode('utf-8').splitlines() if line]
    assert not any(cmd.get('type') == 'prompt' for cmd in sent)
    diagnostics = [e['diagnostic'] for e in events if e.get('type') == 'transport.diagnostic']
    assert diagnostics == [dict(
        phase='rpc_response', code='terminal_status_unavailable',
        original_call_state='not_submitted', thread_bound=True, turn_bound=False)]


@pytest.mark.process_e2e
def test_private_stderr_drains_independently_before_handshake(tmp_path, capfdbinary):
    """A startup failure can fill a pipe before the first RPC response."""
    def launch(child, **kwargs):
        code = 'import sys;sys.stdin.readline();sys.stderr.buffer.write(b"z"*262144);sys.exit(1)'
        return subprocess.Popen([sys.executable, '-c', code], stderr=subprocess.PIPE, **kwargs)

    events = []
    result = pi_transport.run(_transport_argv(tmp_path/'session.jsonl'), 'unused', events.append, popen=launch)
    assert result == 1
    assert capfdbinary.readouterr().err == b'z' * 262144
    assert 'zzzz' not in repr(events)
    assert events[-1]['diagnostic']['original_call_state'] == 'not_submitted'
