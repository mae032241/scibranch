import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from scidiscovery.research_loop import shared_input_views
from scidiscovery.research_loop import worker_execution_bridge as bridge


@pytest.mark.process_e2e
def test_experiment_stdio_call_returns_the_bound_commands_terminal_receipt(tmp_path):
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
        calls = []
        deadline = time.monotonic() + 6
        while len(calls) < 2 and time.monotonic() < deadline:
            submit = directory / 'submit.json'
            message = json.loads(submit.read_bytes()) if submit.exists() else {}
            if message.get('submission_ref') == f'S{len(calls)+1:03d}':
                arguments = message['arguments']
                calls.append(arguments)
                first = len(calls) == 1
                handoff = dict(action='poll_original' if first else 'consume_terminal',
                    same_turn_wait=True, call_id=call_id)
                response = dict(code=0, request=message, submission_ref=message['submission_ref'],
                    result=dict(status='running' if first else 'collected', call_id=call_id, handoff=handoff))
                bridge._publish(directory / 'response.json', bridge._encoded(response))
            else:
                time.sleep(0.01)
        return calls

    requests = [
        request(1, 'initialize', protocolVersion='2025-06-18'),
        request(2, 'tools/list'),
        request(3, 'tools/call', name='exp', arguments=dict(arguments=argv)),
        request(4, 'tools/call', name='exp', arguments=dict(arguments=['bad\x00argument'])),
    ]
    with ThreadPoolExecutor(max_workers=1) as executor:
        host = executor.submit(reply_to_client)
        completed = subprocess.run([sys.executable, '-m', 'scidiscovery.research_loop.experiment_tool',
            '--launcher', str(launcher)], cwd=tmp_path, text=True, capture_output=True, check=True,
            input=''.join(json.dumps(item) + '\n' for item in requests), timeout=8)
        assert host.result() == [argv, query]
    replies = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [reply['id'] for reply in replies] == [1, 2, 3, 4]
    assert replies[1]['result']['tools'][0]['name'] == 'exp'
    assert not replies[2]['result']['isError']
    receipt = json.loads(replies[2]['result']['content'][0]['text'])
    assert (receipt['status'], receipt['call_id'], receipt['handoff']['action']) == (
        'collected', call_id, 'consume_terminal')
    assert replies[3]['result']['isError']
