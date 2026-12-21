#!/usr/bin/env python3
"""Mechanical CLI peer for task transport tests; never runs scientific commands.

Invoked as ``docker`` it supplies exact original receipts and process snapshots.
Invoked as ``codex`` it drives the real stdio MCP twice through the native guard.
No Docker daemon, SDK, HOME, provider, or scientific permissions are consulted.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(os.environ['TASK_TRANSPORT_FIXTURE_ROOT'])
BASELINE = 'PID STARTED\n101 Mon Nov 16 00:00:00 2026\n'


def native():
    settings = [sys.argv[index + 1] for index, arg in enumerate(sys.argv[:-1]) if arg == '-c']
    config = next(value.split('=', 1)[1] for value in settings
        if value.startswith('mcp_servers.original_task.args='))
    requests = [dict(jsonrpc='2.0', id=index, method='tools/call',
        params=dict(name='task_exec', arguments=dict(command=command, timeout_seconds=.01)))
        for index, command in enumerate(('transport-timeout', 'independent-success'), 1)]
    process = subprocess.Popen([sys.executable, '-B', *json.loads(config)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    transcript = []
    try:
        for request in requests:
            process.stdin.write(json.dumps(request) + '\n')
            process.stdin.flush()
            response = json.loads(process.stdout.readline())
            transcript.append(response)
            if request['id'] == 1:
                originals = sorted(ROOT.joinpath('originals').iterdir())
                (ROOT / 'first-original.json').write_bytes(originals[0].read_bytes())
        # Recover only the exact first call; the command is never resubmitted.
        first = json.loads((ROOT / 'first-original.json').read_text())
        process.stdin.write(json.dumps(dict(jsonrpc='2.0', id=3, method='tools/call',
            params=dict(name='task_call', arguments=dict(call_id=first['call_id'])))) + '\n')
        process.stdin.flush()
        transcript.append(json.loads(process.stdout.readline()))
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    (ROOT / 'transcript.json').write_text(json.dumps(transcript))
    print(json.dumps(dict(type='thread.started', thread_id='mechanical-transport-only')))


def docker():
    args = sys.argv[1:]
    if args[0] == 'exec':
        assert args[1:5] == ['--user', '0', '--workdir', '/' if 'native-read' in args else '/app']
        assert args[5] == 'a' * 64
        assert args[6] == '/usr/local/bin/python'
        if 'native-read' in args:
            index = args.index('native-read')
            target = ROOT / 'evidence' / Path(args[index + 1]).name
            if not target.exists():
                return 44
            sys.stdout.buffer.write(target.read_bytes()[:int(args[index + 2])])
            return 0
        call_id = args[args.index('--call-id') + 1]
        receipt = args[args.index('--receipt') + 1]
        command = args[args.index('--command') + 1]
        # Prove the host original exists before the first executor side effect.
        original_path = ROOT / 'native-root' / ('task-call-' + call_id + '.json')
        original = json.loads(original_path.read_text())
        assert original['receipt'] == receipt and original['command'] == command
        (ROOT / 'originals').mkdir(exist_ok=True)
        (ROOT / 'originals' / (call_id + '.json')).write_bytes(original_path.read_bytes())
        with (ROOT / 'executions.jsonl').open('a') as stream:
            stream.write(json.dumps(dict(call_id=call_id, command=command)) + '\n')
        state = os.environ.get('TASK_TRANSPORT_FIRST_STATE', 'missing')
        terminal = dict(call_id=call_id, reason='exited', returncode=0, cleanup_confirmed=True)
        if command == 'transport-timeout':
            if state != 'missing':
                terminal.update(reason='cleanup_unconfirmed' if state == 'active' else 'exited',
                    returncode=None if state == 'active' else 7, cleanup_confirmed=state != 'active')
                (ROOT / 'evidence' / Path(receipt).name).write_text(json.dumps(terminal))
            if state in ('active', 'clean-active'):
                (ROOT / 'active').touch()
            time.sleep(12)  # Real subprocess.TimeoutExpired at the MCP boundary.
            raise AssertionError('the timed-out mechanical transport must have been terminated')
        assert command == 'independent-success'
        (ROOT / 'evidence' / Path(receipt).name).write_text(json.dumps(terminal))
        print(json.dumps(dict(terminal, stdout='mechanical-success', stderr='')))
        return 0
    if args[0] == 'cp':
        container, path = args[1].split(':', 1)
        assert container == 'a' * 64
        source = ROOT / 'evidence' / Path(path).name
        if not source.exists():
            print('mechanical original receipt missing', file=sys.stderr)
            return 1
        Path(args[2]).write_bytes(source.read_bytes())
        return 0
    if args[0] == 'top':
        assert args[1:] == ['a' * 64, '-eo', 'pid,lstart']
        print(BASELINE, end='')
        if (ROOT / 'active').exists():
            print('202 Mon Nov 16 00:00:01 2026')
        return 0
    if args[0] == 'stop':
        assert args[1:] == ['--time', '2', 'a' * 64]
        (ROOT / 'container-stopped').touch()
        return 0
    if args[0] == 'inspect':
        assert args[1:] == ['a' * 64]
        print(json.dumps([dict(State=dict(Running=not (ROOT / 'container-stopped').exists()))]))
        return 0
    raise AssertionError('unexpected mechanical docker operation: ' + repr(args))


if __name__ == '__main__':
    if Path(sys.argv[0]).name == 'codex':
        native()
    else:
        raise SystemExit(docker())
