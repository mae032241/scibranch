"""Task-local stdio tool for the existing managed experiment launcher."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import delivery_review, experiment_client
from .experiments import PROBE_DEFAULT_TIMEOUT_SECONDS, REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS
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
        'The call waits for the original result by default. Supported executors accept --timeout-seconds N '
        '(positive integer, capped by configured max_seconds and research deadline; see capabilities). '
        '--wait-seconds controls early receipt only. Use query or resume to recover an original handle.'),
    inputSchema=dict(
        type='object',
        properties=dict(arguments=dict(type='array', items=dict(type='string'), maxItems=MAX_ARGUMENTS)),
        required=['arguments'],
        additionalProperties=False,
    ),
)
REVIEW_PROBE_TOOL = dict(TOOL, description=(
    'Check an exact frozen delivery candidate with a temporary reviewer script. '
    'Use run --probe --script code/check.py --candidate <exact-full-frozen-reference> '
    '[--timeout-seconds N], help, or query --call-id <id>. '
    f'A fresh allowance of at most {delivery_review.MAX_PROBE_CALLS} accepted probes for this review step '
    '(independent of prior review rounds). Probes return stdout/stderr only. '
    f'Default {REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS}s, override with --timeout-seconds N. '
    'Execution is bounded by executor max_seconds and the research deadline. '
    'The private execution scratch has the read-only candidate at ../candidate.'))
EXTRACT_PROBE_TOOL = dict(TOOL, description=(
    'Inspect original task files read-only with a temporary extraction script. '
    'Use run --probe --script code/<entry> [--timeout-seconds N], help, or query --call-id <id>. '
    'Each probe runs in private execution scratch, reads original task files directly in place '
    'with no copying or hashing, and returns stdout/stderr only. '
    f'Default {PROBE_DEFAULT_TIMEOUT_SECONDS}s, override with --timeout-seconds N. '
    'Execution is bounded by executor max_seconds and the research deadline.'))
# Separate native bootstrap diagnostics from stderr authored by the task.
_SHELL_STARTED = b'scid-workspace-shell-started\n'
SHELL_MAX_COMMAND_BYTES = 32 * 1024
SHELL_MAX_OUTPUT_BYTES = 64 * 1024
SHELL_TOOL = dict(
    name='shell',
    description=('Run a non-login Bash command in the current task workspace under the original '
        'native sandbox. Use exp for managed experiments. Commands have a finite deadline; '
        'never replay an uncertain experiment after a timeout.'),
    inputSchema=dict(type='object', properties=dict(command=dict(type='string', maxLength=SHELL_MAX_COMMAND_BYTES)),
        required=['command'], additionalProperties=False),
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


class _ShellLaunchError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _shell_launch(launcher, params, *, native_home):
    """Accept only the native client's original effective sandbox, unchanged.

    The reserved metadata is supplied by Codex, never by model tool arguments.
    Neither server environment variables nor a legacy policy reconstruction can
    stand in for this state. Unsupported native profiles fail before execution.
    """
    from . import native_execution
    work = launcher.parents[2]
    metadata = params.get('_meta')
    state = metadata.get('codex/sandbox-state') if isinstance(metadata, dict) else None
    native = metadata.get('codex/sandbox-launcher') if isinstance(metadata, dict) else None
    if not isinstance(state, dict):
        raise _ShellLaunchError('original_sandbox_unavailable')
    if native is not None and not isinstance(native, dict):
        raise _ShellLaunchError('original_sandbox_unsupported')
    profile = state.get('permissionProfile')
    filesystem = profile.get('file_system') if isinstance(profile, dict) else None
    if (state.get('sandboxCwd') != work.as_uri()
            or not isinstance(profile, dict) or profile.get('type') != 'managed'
            or profile.get('network') != 'restricted'
            or not isinstance(filesystem, dict) or filesystem.get('type') != 'restricted'
            or not isinstance(filesystem.get('entries'), list)
            or any(not isinstance(entry, dict) or entry.get('access') not in ('read', 'write', 'none')
                or not isinstance(entry.get('path'), dict) for entry in filesystem['entries'])
            or type(state.get('useLegacyLandlock')) is not bool
            or type(state.get('useMxc')) is not bool):
        raise _ShellLaunchError('original_sandbox_unsupported')
    sandbox = state.get('codexLinuxSandboxExe')
    executable = sandbox if native is None else native.get('codexExecutable')
    if (not isinstance(executable, str) or not isinstance(sandbox, str)
            or '\x00' in executable or '\x00' in sandbox
            or not Path(executable).is_absolute() or not Path(sandbox).is_absolute()):
        raise _ShellLaunchError('original_sandbox_unsupported')
    try:
        if Path(executable).resolve(strict=True) != Path(executable):
            raise _ShellLaunchError('original_sandbox_unsupported')
        program = native_execution._native_program([executable])
        if str(program) != executable:
            raise _ShellLaunchError('original_sandbox_unsupported')
        same_program = Path(sandbox).samefile(program)
    except _ShellLaunchError:
        raise
    except Exception:
        raise _ShellLaunchError('original_sandbox_executable_unavailable') from None
    if not same_program:
        raise _ShellLaunchError('original_sandbox_executable_mismatch')
    # Native sessions may supply an arg0-linux symlink to this executable.
    # Pin its verified target so Codex never follows the mutable alias again;
    # every original permission and sandbox option remains unchanged.
    launch_state = state if sandbox == str(program) else dict(state, codexLinuxSandboxExe=str(program))
    # Both the wrapper and payload start without ambient credentials, Python
    # injection variables, BASH_ENV, user PATH or server sandbox metadata.
    # Codex dispatches its Linux helper by argv[0]. In a temporary native
    # home it skips installing its usual PATH aliases. Pin the helper to
    # the same native executable in this call's private bootstrap directory.
    (Path(native_home)/'codex-linux-sandbox').symlink_to(program)
    environment = dict(PATH=str(native_home)+':/usr/bin:/bin', LANG='C.UTF-8',
        HOME=str(native_home), CODEX_HOME=str(native_home))
    payload = ['/usr/bin/env', '-i', 'PATH='+experiment_client.child_path(launcher),
        'LANG=C.UTF-8', 'HOME='+str(work), '/bin/sh', '-c',
        'printf "%s" "$1" >&2 && shift && exec "$@"', 'scid-shell', _SHELL_STARTED.decode('ascii'),
        '/bin/bash', '--noprofile', '--norc', '-c', params['arguments']['command']]
    command = [str(program), 'sandbox', '--sandbox-state-json',
        json.dumps(launch_state, ensure_ascii=True, allow_nan=False), '--', *payload]
    # Codex consumes sandboxCwd from the original state inside its sandbox.
    # Its own bootstrap must run outside writable task configuration instead.
    return command, Path(native_home), environment


def _kill_shell_group(process):
    # A shell may exit while a background child still owns a pipe. Killing the
    # original session's process group also handles that case.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class _ShellCancelled(Exception):
    pass


def _shell_output(process, timeout, cancelled):
    """Drain both pipes with fixed storage and one deadline, including children."""
    output = [bytearray(), bytearray()]
    truncated = [False, False]
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        for index, pipe in enumerate((process.stdout, process.stderr)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, index)
        while selector.get_map() or process.poll() is None:
            if cancelled is not None and cancelled.is_set():
                raise _ShellCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            events = selector.select(min(remaining, 0.1))
            for key, _ in events:
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                index = key.data
                bound = SHELL_MAX_OUTPUT_BYTES + (4096 if index == 1 else 0)
                available = bound - len(output[index])
                output[index].extend(chunk[:available])
                truncated[index] |= len(chunk) > available
        process.wait()
    return output, truncated


def _shell_call(launcher, params, *, output_repair=False, client_timeout=None, cancelled=None):
    if output_repair:
        return _client_error('known_not_started', 'output_repair_only',
            'Output repair permits original results only; no workspace command was started.')
    arguments = params.get('arguments')
    if (params.get('name') != SHELL_TOOL['name'] or not isinstance(arguments, dict)
            or set(arguments) != {'command'} or not isinstance(arguments['command'], str)
            or not arguments['command'].strip() or '\x00' in arguments['command']):
        return _client_error('known_not_started', 'invalid_shell_arguments', 'Pass a bounded command string.')
    try:
        if len(arguments['command'].encode('utf-8')) > SHELL_MAX_COMMAND_BYTES:
            return _client_error('known_not_started', 'invalid_shell_arguments', 'Pass a bounded command string.')
    except UnicodeEncodeError:
        return _client_error('known_not_started', 'invalid_shell_arguments', 'Pass a valid UTF-8 command string.')
    timeout = CLIENT_TIMEOUT_SECONDS if client_timeout is None else client_timeout
    if (type(timeout) not in (int, float)
            or not 0 < timeout <= MAX_TIMEOUT_SECONDS - TOOL_TIMEOUT_MARGIN_SECONDS
            or not math.isfinite(timeout)):
        return _client_error('known_not_started', 'invalid_deadline',
            'A supported finite workspace command deadline is required.')
    with tempfile.TemporaryDirectory(prefix='scid-shell-native-') as native_home:
        try:
            if launcher is None:
                raise _ShellLaunchError('original_sandbox_unavailable')
            command, cwd, environment = _shell_launch(launcher, params, native_home=native_home)
        except _ShellLaunchError as error:
            return _client_error('known_not_started', error.reason,
                'The original supported native sandbox and task workspace are required.')
        except Exception:
            # Native implementation errors can contain private paths/configuration.
            return _client_error('known_not_started', 'original_sandbox_unavailable',
                'The original supported native sandbox and task workspace are required.')
        if cancelled is not None and cancelled.is_set():
            return _client_error('known_not_started', 'shell_cancelled',
                'The workspace command was cancelled before launch.')
        try:
            process = subprocess.Popen(command, cwd=cwd, env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
        except OSError as error:
            return _client_error('known_not_started', 'shell_launch_failed',
                'The native workspace command could not start.',
                error_type=type(error).__name__, errno=error.errno)
        try:
            output, truncated = _shell_output(process, timeout, cancelled)
        except (OSError, subprocess.TimeoutExpired, _ShellCancelled) as error:
            reason = ('shell_cancelled' if isinstance(error, _ShellCancelled) else
                'shell_timeout' if isinstance(error, subprocess.TimeoutExpired) else 'shell_io_error')
            return _client_error('unknown', reason,
                'The command may have performed effects. Reconcile original experiment handles '
                'before any further action; never replay an uncertain run.')
        finally:
            _kill_shell_group(process)
            process.stdout.close()
            process.stderr.close()
            process.wait()
    # Bootstrap stderr can contain private native paths. Expose only the
    # command's own stream; a missing boundary cannot attest to its effects.
    _, started, stderr = output[1].partition(_SHELL_STARTED)
    if not started:
        return _client_error('unknown', 'native_shell_start_unconfirmed',
            'Check original experiment handles before retrying.', returncode=process.returncode)
    truncated[1] |= len(stderr) > SHELL_MAX_OUTPUT_BYTES
    return _text(json.dumps(dict(status='completed', returncode=process.returncode,
        stdout=output[0].decode('utf-8', errors='replace'),
        stderr=stderr[:SHELL_MAX_OUTPUT_BYTES].decode('utf-8', errors='replace'),
        stdout_truncated=truncated[0], stderr_truncated=truncated[1])),
        error=process.returncode != 0)


def _call(launcher, params, *, output_repair=False, client_timeout=None, review_probe=False, extract_probe=False):
    if output_repair:
        reason = 'output_repair_no_execution' if review_probe or extract_probe else 'output_repair_only'
        return _client_error('known_not_started', reason,
            'Output repair permits original results only; no experiment client was started.')
    arguments = params.get('arguments')
    if (params.get('name') != TOOL['name'] or not isinstance(arguments, dict)
            or set(arguments) != {'arguments'} or not isinstance(arguments['arguments'], list)
            or len(arguments['arguments']) > MAX_ARGUMENTS
            or any(not isinstance(arg, str) or '\x00' in arg for arg in arguments['arguments'])):
        return _text('Pass the argument tokens after exp as an array of strings.', error=True)
    tokens=arguments['arguments']
    if review_probe and (not tokens or not (tokens[0] in {'help','query'}
            or tokens[0]=='run' and '--probe' in tokens)):
        return _client_error('known_not_started','review_probe_only',
            'This review permits only candidate probes, probe help and original-call queries.')
    if review_probe and tokens[0]=='help':
        return _text(REVIEW_PROBE_TOOL['description'])
    if extract_probe:
        if not tokens or not (tokens[0] in {'help','query'} or (
                tokens[0]=='run' and '--probe' in tokens[1:]
                and not any(token=='--candidate' or token.startswith('--candidate=') for token in tokens[1:]))):
            return _client_error('known_not_started','extract_probe_only',
                'Extraction consultations permit only extraction probes, probe help and original-call queries.')
        if tokens[0]=='help':
            return _text(EXTRACT_PROBE_TOOL['description'])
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


def serve(launcher, requests, responses, *, output_repair=False, client_timeout=None,
          workspace_shell=False, review_probe=False, extract_probe=False):
    """Keep reading cancellation/EOF while one workspace shell owns execution.

    The existing direct experiment call stays synchronous. Shell execution is
    never queued or replayed: overlapping tool calls receive a bounded refusal.
    """
    workspace_shell=workspace_shell and not (review_probe or extract_probe)
    active = None
    response_lock = threading.Lock()

    def send(reply):
        encoded = (json.dumps(reply, ensure_ascii=True, allow_nan=False) + '\n').encode()
        with response_lock:
            responses.write(encoded)
            responses.flush()

    def run_shell(reply, params, cancelled, done):
        try:
            reply['result'] = _shell_call(launcher, params, output_repair=output_repair,
                client_timeout=client_timeout, cancelled=cancelled)
        except Exception:
            reply['result'] = _client_error('unknown', 'shell_io_error',
                'Reconcile original experiment handles before any further action; never replay an uncertain run.')
        # Process cleanup is complete. Publish this before the reply so the
        # client's next call cannot mistake response delivery for execution.
        done.set()
        try:
            send(reply)
        except (OSError, ValueError):
            cancelled.set()

    try:
        for raw in iter(lambda: requests.readline(MAX_FRAME_BYTES + 1), b''):
            if len(raw) > MAX_FRAME_BYTES:
                return
            try:
                request = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(request, dict):
                continue
            method = request.get('method')
            params = request.get('params')
            params = params if isinstance(params, dict) else {}
            if active is not None and active[3].is_set():
                active[0].join()
                active = None
            if method == 'notifications/cancelled':
                request_id = params.get('requestId')
                if (active is not None and type(request_id) is type(active[2])
                        and request_id == active[2]):
                    active[1].set()
                continue
            if type(request.get('id')) not in (int, str):
                continue
            reply = dict(jsonrpc='2.0', id=request['id'])
            if method == 'initialize':
                version = params.get('protocolVersion')
                version = version if isinstance(version, str) and version in PROTOCOLS else '2024-11-05'
                capabilities = dict(tools={})
                if workspace_shell:
                    capabilities['experimental'] = {'codex/sandbox-state': {}, 'codex/sandbox-state-meta': {}}
                reply['result'] = dict(protocolVersion=version, capabilities=capabilities,
                    serverInfo=dict(name='scid_experiment', version='1'))
            elif method == 'ping':
                reply['result'] = {}
            elif method == 'tools/list':
                tool=EXTRACT_PROBE_TOOL if extract_probe else REVIEW_PROBE_TOOL if review_probe else TOOL
                reply['result'] = dict(tools=[tool, SHELL_TOOL] if workspace_shell else [tool])
            elif method == 'tools/call':
                if active is not None:
                    reply['result'] = _client_error('known_not_started', 'workspace_command_in_progress',
                        'A workspace command already owns execution; this call was not started.')
                elif workspace_shell and params.get('name') == SHELL_TOOL['name'] and not output_repair:
                    cancelled = threading.Event()
                    done = threading.Event()
                    worker = threading.Thread(target=run_shell, args=(reply, params, cancelled, done),
                        name='scid-workspace-shell')
                    active = worker, cancelled, request['id'], done
                    worker.start()
                    continue
                else:
                    call = _shell_call if workspace_shell and params.get('name') == SHELL_TOOL['name'] else _call
                    options=dict(output_repair=output_repair,client_timeout=client_timeout)
                    if review_probe:options['review_probe']=True
                    if extract_probe:options['extract_probe']=True
                    reply['result'] = call(launcher, params, **options)
            else:
                reply['error'] = dict(code=-32601, message='Unknown method')
            send(reply)
    finally:
        if active is not None:
            active[1].set()
            active[0].join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--launcher', type=Path)
    mode.add_argument('--output-repair', action='store_true')
    parser.add_argument('--workspace-shell', action='store_true')
    parser.add_argument('--review-probe-only', action='store_true')
    parser.add_argument('--extract-probe-only', action='store_true')
    parser.add_argument('--client-timeout-seconds', type=int, default=CLIENT_TIMEOUT_SECONDS)
    options = parser.parse_args()
    if options.workspace_shell and (options.review_probe_only or options.extract_probe_only):
        parser.error('probe modes do not support a workspace shell')
    if options.review_probe_only and options.extract_probe_only:
        parser.error('review and extraction probe modes are mutually exclusive')
    if not 0 < options.client_timeout_seconds <= MAX_TIMEOUT_SECONDS - TOOL_TIMEOUT_MARGIN_SECONDS:
        parser.error('expected a supported positive finite experiment client timeout')
    if options.output_repair:
        serve(None, sys.stdin.buffer, sys.stdout.buffer, output_repair=True,
            workspace_shell=options.workspace_shell, review_probe=options.review_probe_only,
            extract_probe=options.extract_probe_only)
        return
    launcher = options.launcher
    if (not launcher.is_absolute() or launcher.resolve() != launcher
            or launcher.parts[-3:] != ('work', '.task-bin', 'exp')):
        parser.error('expected the exact task experiment launcher')
    mode = launcher.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o222 or not mode & stat.S_IXUSR:
        parser.error('expected a read-only executable launcher')
    if options.workspace_shell:
        # A normal MCP stop must unwind the active call's process-group cleanup.
        # SIGKILL and same-user detached sessions remain host-owned boundaries.
        def terminate(signum, frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, terminate)
    serve(launcher, sys.stdin.buffer, sys.stdout.buffer, client_timeout=options.client_timeout_seconds,
        workspace_shell=options.workspace_shell,review_probe=options.review_probe_only,extract_probe=options.extract_probe_only)


if __name__ == '__main__':
    main()
