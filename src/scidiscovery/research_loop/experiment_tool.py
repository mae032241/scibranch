"""Task-local stdio tool for the existing managed experiment launcher."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import stat
import subprocess
import sys
import time

from . import experiment_client
from .worker_execution_bridge import MAX_BYTES, WAIT_SECONDS


MAX_FRAME_BYTES = 64 * 1024
MAX_ARGUMENTS = 128
CLIENT_TIMEOUT_MARGIN_SECONDS = experiment_client.RECEIPT_GRACE_SECONDS
TOOL_TIMEOUT_MARGIN_SECONDS = experiment_client.RECEIPT_GRACE_SECONDS
# Keep both the native numeric encoder and platform duration arithmetic within
# a supported finite range. The host enforces the scientific budget.
MAX_TIMEOUT_SECONDS = experiment_client.MAX_TRANSPORT_SECONDS
CLIENT_TIMEOUT_SECONDS = WAIT_SECONDS + CLIENT_TIMEOUT_MARGIN_SECONDS
TOOL = dict(
    name='exp',
    description=('Invoke the current task’s managed experiment command. Pass argument tokens after exp. '
        'The call waits for the original result by default. Use query or resume to recover an original handle.'),
    inputSchema=dict(
        type='object',
        properties=dict(arguments=dict(type='array', items=dict(type='string'), maxItems=MAX_ARGUMENTS)),
        required=['arguments'],
        additionalProperties=False,
    ),
)
PROTOCOLS = {'2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'}


def client_timeout_seconds(settings):
    return experiment_client.rpc_timeout_seconds(settings) + CLIENT_TIMEOUT_MARGIN_SECONDS


def _communicate(process, timeout):
    # subprocess's poll timeout has a smaller platform range than our accepted
    # duration. Retrying communicate preserves its original buffered output.
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.communicate(timeout=min(remaining, WAIT_SECONDS))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise


def _text(value, *, error=False):
    return dict(content=[dict(type='text', text=value)], isError=error)


def _client_error(status, reason, note, **facts):
    return _text(json.dumps(dict(status=status, reason=reason, note=note, **facts)), error=True)


def _unknown_receipt(reason, **facts):
    return _client_error('unknown', reason, 'The experiment client did not return an exact receipt. '
        'Reconcile only a known original submission reference. Never replay an uncertain run.', **facts)


def _call(launcher, params, *, output_repair=False, client_timeout=None):
    if output_repair:
        return _client_error('known_not_started', 'output_repair_only',
            'Output repair permits original results only; no experiment client was started.')
    arguments = params.get('arguments')
    if (params.get('name') != TOOL['name'] or not isinstance(arguments, dict)
            or set(arguments) != {'arguments'} or not isinstance(arguments['arguments'], list)
            or len(arguments['arguments']) > MAX_ARGUMENTS
            or any(not isinstance(arg, str) or '\x00' in arg for arg in arguments['arguments'])):
        return _text('Pass the argument tokens after exp as an array of strings.', error=True)
    try:
        process = subprocess.Popen(
            [str(launcher), *arguments['arguments']], cwd=launcher.parents[2],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as error:
        return _client_error('known_not_started', 'client_launch_failed',
            'The experiment client could not start. Check the task launcher.',
            error_type=type(error).__name__, errno=error.errno)
    with process:
        try:
            stdout, stderr = _communicate(process,
                CLIENT_TIMEOUT_SECONDS if client_timeout is None else client_timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            process.kill()
            return _unknown_receipt('client_timeout' if isinstance(error, subprocess.TimeoutExpired)
                else 'client_io_error')
    if len(stdout) > MAX_BYTES:
        return _unknown_receipt('receipt_exceeds_bound', returncode=process.returncode)
    try:
        text=stdout.decode('utf-8').rstrip('\n')
        if isinstance(json.loads(text),dict):return _text(text)
    except ValueError:
        pass
    # Keep only a bounded class of stderr diagnostics. Raw text may contain
    # task paths, argv or provider credentials.
    stderr_tail=stderr[-2048:]
    error_type=next((kind for kind in ('ModuleNotFoundError','ImportError','PermissionError')
        if (kind+':').encode() in stderr_tail),None)
    return _unknown_receipt('invalid_client_receipt',returncode=process.returncode,
        **(dict(stderr_type=error_type) if error_type else dict(stderr_present=bool(stderr))))


def serve(launcher, requests, responses, *, output_repair=False, client_timeout=None):
    """Reply on the same tool request after the bound client returns."""
    for raw in iter(lambda: requests.readline(MAX_FRAME_BYTES + 1), b''):
        if len(raw) > MAX_FRAME_BYTES:
            return
        try:
            request = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(request, dict) or type(request.get('id')) not in (int,str):
            continue
        reply = dict(jsonrpc='2.0', id=request['id'])
        method = request.get('method')
        params = request.get('params')
        params = params if isinstance(params, dict) else {}
        if method == 'initialize':
            version = params.get('protocolVersion')
            version = version if isinstance(version, str) and version in PROTOCOLS else '2024-11-05'
            reply['result'] = dict(protocolVersion=version, capabilities=dict(tools={}),
                serverInfo=dict(name='scid_experiment', version='1'))
        elif method == 'ping':
            reply['result'] = {}
        elif method == 'tools/list':
            reply['result'] = dict(tools=[TOOL])
        elif method == 'tools/call':
            reply['result'] = _call(launcher, params, output_repair=output_repair,
                client_timeout=client_timeout)
        else:
            reply['error'] = dict(code=-32601, message='Unknown method')
        responses.write((json.dumps(reply, ensure_ascii=True, allow_nan=False) + '\n').encode())
        responses.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--launcher', type=Path)
    mode.add_argument('--output-repair', action='store_true')
    parser.add_argument('--client-timeout-seconds', type=int, default=CLIENT_TIMEOUT_SECONDS)
    options = parser.parse_args()
    if not 0 < options.client_timeout_seconds <= MAX_TIMEOUT_SECONDS - TOOL_TIMEOUT_MARGIN_SECONDS:
        parser.error('expected a supported positive finite experiment client timeout')
    if options.output_repair:
        serve(None, sys.stdin.buffer, sys.stdout.buffer, output_repair=True)
        return
    launcher = options.launcher
    if (not launcher.is_absolute() or launcher.resolve() != launcher
            or launcher.parts[-3:] != ('work', '.task-bin', 'exp')):
        parser.error('expected the exact task experiment launcher')
    mode = launcher.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o222 or not mode & stat.S_IXUSR:
        parser.error('expected a read-only executable launcher')
    serve(launcher, sys.stdin.buffer, sys.stdout.buffer, client_timeout=options.client_timeout_seconds)


if __name__ == '__main__':
    main()
