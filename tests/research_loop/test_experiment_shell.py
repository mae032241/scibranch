import copy
from io import BytesIO
import json
import selectors
import subprocess
import sys
import threading
import time

import pytest

from scidiscovery.research_loop import experiment_client, experiment_tool, native


def _params(work, command='printf ok', *, program='/usr/bin/codex'):
    state = dict(permissionProfile=dict(type='managed',
        file_system=dict(type='restricted', entries=[
            dict(path=dict(type='special', value=dict(kind='root')), access='read'),
            dict(path=dict(type='path', path=str(work)), access='write')]),
        network='restricted'), codexLinuxSandboxExe=program, sandboxCwd=work.as_uri(),
        useLegacyLandlock=False, useMxc=False)
    return dict(name='shell', arguments=dict(command=command), _meta={
        'codex/sandbox-state': state, 'codex/sandbox-launcher': dict(codexExecutable=program)})


@pytest.fixture
def native_program(tmp_path, monkeypatch):
    # This fixture models the Linux Codex sandbox, including its ELF check.
    monkeypatch.setattr(sys, 'platform', 'linux')
    program = tmp_path/'codex'
    program.write_bytes(b'\x7fELFtest-native-program')
    program.chmod(0o700)
    return program


def test_workspace_shell_inventory_and_repair_are_identical_and_repair_never_launches(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('repair must not launch a process')
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen', forbidden)
    requests = [dict(id=1, method='initialize'), dict(id=2, method='tools/list'),
        dict(id=3, method='tools/call', params=dict(name='shell', arguments=dict(command='true')))]
    encoded = b''.join((json.dumps(row)+'\n').encode() for row in requests)
    active, repair = BytesIO(), BytesIO()
    experiment_tool.serve(None, BytesIO(encoded.splitlines(keepends=True)[0]
        + encoded.splitlines(keepends=True)[1]), active, workspace_shell=True)
    experiment_tool.serve(None, BytesIO(encoded), repair, workspace_shell=True, output_repair=True)
    rows = [json.loads(row) for row in repair.getvalue().splitlines()]
    assert rows[:2] == [json.loads(row) for row in active.getvalue().splitlines()]
    assert rows[0]['result']['capabilities']['experimental'] == {
        'codex/sandbox-state': {}, 'codex/sandbox-state-meta': {}}
    assert rows[1]['result']['tools'] == [experiment_tool.TOOL, experiment_tool.SHELL_TOOL]
    assert json.loads(rows[2]['result']['content'][0]['text'])['status'] == 'known_not_started'


def test_workspace_shell_registration_is_opt_in():
    response = BytesIO()
    experiment_tool.serve(None, BytesIO(b'{"id":1,"method":"tools/list"}\n'), response)
    assert json.loads(response.getvalue())['result']['tools'] == [experiment_tool.TOOL]


@pytest.mark.parametrize('mutation', ['missing', 'cwd', 'full_access', 'filesystem',
    'network', 'boolean', 'executable', 'model_arguments'])
def test_workspace_shell_fails_closed_before_launch(tmp_path, monkeypatch, mutation):
    launcher = tmp_path/'work/.task-bin/exp'
    params = _params(tmp_path)
    state = params['_meta']['codex/sandbox-state']
    if mutation == 'missing':
        params.pop('_meta')
    elif mutation == 'cwd':
        state['sandboxCwd'] = (tmp_path/'other').as_uri()
    elif mutation == 'full_access':
        state['permissionProfile'] = dict(type='unrestricted')
    elif mutation == 'filesystem':
        state['permissionProfile']['file_system'] = dict(type='unrestricted')
    elif mutation == 'network':
        state['permissionProfile']['network'] = 'enabled'
    elif mutation == 'boolean':
        state['useMxc'] = 'false'
    elif mutation == 'executable':
        params['_meta']['codex/sandbox-launcher']['codexExecutable'] = str(tmp_path/'missing-codex')
    else:
        params['arguments']['_meta'] = params['_meta']
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen',
        lambda *args, **kwargs: pytest.fail('unsupported state must not launch'))
    result = experiment_tool._shell_call(launcher, params)
    assert result['isError']
    body = json.loads(result['content'][0]['text'])
    assert body['status'] == 'known_not_started'
    assert body['reason'] == {'missing': 'original_sandbox_unavailable',
        'executable': 'original_sandbox_executable_unavailable',
        'model_arguments': 'invalid_shell_arguments'}.get(mutation, 'original_sandbox_unsupported')


def test_workspace_shell_passes_original_state_and_sanitizes_both_environments(tmp_path, monkeypatch,
        native_program):
    launcher = tmp_path/'work/.task-bin/exp'
    params = _params(tmp_path, 'printf "%s" "$SECRET"; exp query --call-id original',
        program=str(native_program))
    original = copy.deepcopy(params['_meta']['codex/sandbox-state'])
    monkeypatch.setenv('SECRET', 'never-visible')
    monkeypatch.setenv('BASH_ENV', '/tmp/inject')
    monkeypatch.setenv('PYTHONPATH', '/private/module')
    native_home = tmp_path/'private-native-home'
    native_home.mkdir(mode=0o700)
    command, cwd, environment = experiment_tool._shell_launch(launcher, params, native_home=native_home)
    assert cwd == native_home
    assert command[:3] == [str(native_program), 'sandbox', '--sandbox-state-json']
    assert json.loads(command[3]) == original
    assert command[4] == '--'
    assert '-C' not in command
    assert command[5:7] == ['/usr/bin/env', '-i']
    assert command[-5:] == ['/bin/bash', '--noprofile', '--norc', '-c', params['arguments']['command']]
    assert command[7] == 'PATH='+experiment_client.child_path(launcher)
    assert (native_home/'codex-linux-sandbox').readlink()==native_program
    assert environment == dict(PATH=str(native_home)+':/usr/bin:/bin', LANG='C.UTF-8',
        HOME=str(native_home), CODEX_HOME=str(native_home))
    assert 'HOME='+str(tmp_path) in command
    assert 'never-visible' not in json.dumps((command, environment))
    assert params['_meta']['codex/sandbox-state'] == original


def test_workspace_shell_payload_shares_native_runtime_path_without_ambient_path(tmp_path, monkeypatch,
        native_program):
    launcher = tmp_path/'work/.task-bin/exp'
    monkeypatch.setattr(experiment_client.sys, 'executable', '/opt/scid-python/bin/python')
    monkeypatch.setattr(experiment_client.sys, 'prefix', '/opt/scid-python')
    monkeypatch.setattr(experiment_client.os, 'defpath', '/usr/bin:/bin:/usr/local/bin')
    monkeypatch.setenv('PATH', '/private/ambient/bin')
    native_home = tmp_path/'private-native-home'
    native_home.mkdir(mode=0o700)
    command, _, environment = experiment_tool._shell_launch(launcher,
        _params(tmp_path, program=str(native_program)),
        native_home=native_home)
    expected = str(launcher.parent)+':/opt/scid-python/bin:/usr/local/bin:/usr/bin:/bin'
    assert native._experiment_child_path(launcher) == expected
    assert command[7] == 'PATH='+expected
    assert environment['PATH'] == str(native_home)+':/usr/bin:/bin'
    assert '/private/ambient/bin' not in json.dumps((command, environment))


def test_workspace_shell_uses_original_native_executable_without_optional_launcher(tmp_path, native_program):
    params = _params(tmp_path, program=str(native_program))
    params['_meta'].pop('codex/sandbox-launcher')
    native_home = tmp_path/'private-native-home'
    native_home.mkdir(mode=0o700)
    command, cwd, _ = experiment_tool._shell_launch(tmp_path/'work/.task-bin/exp', params,
        native_home=native_home)
    assert command[0] == params['_meta']['codex/sandbox-state']['codexLinuxSandboxExe']
    assert cwd == native_home


def test_workspace_shell_pins_verified_native_alias_without_changing_permissions(tmp_path, native_program):
    alias = tmp_path/'arg0-linux/codex-linux-sandbox'
    alias.parent.mkdir()
    alias.symlink_to(native_program)
    params = _params(tmp_path, program=str(native_program))
    state = params['_meta']['codex/sandbox-state']
    state.update(codexLinuxSandboxExe=str(alias), useLegacyLandlock=True, useMxc=True)
    original = copy.deepcopy(params)
    native_home = tmp_path/'private-native-home'
    native_home.mkdir(mode=0o700)
    command, _, _ = experiment_tool._shell_launch(tmp_path/'work/.task-bin/exp', params,
        native_home=native_home)
    assert command[0] == str(native_program)
    assert json.loads(command[3]) == dict(state, codexLinuxSandboxExe=str(native_program))
    assert (native_home/'codex-linux-sandbox').readlink() == native_program
    assert params == original


@pytest.mark.parametrize('alias_kind', ['missing', 'dangling', 'mismatch'])
def test_workspace_shell_rejects_unverified_native_alias_before_launch(tmp_path, monkeypatch,
        native_program, alias_kind):
    alias = tmp_path/'codex-linux-sandbox'
    if alias_kind == 'dangling':
        alias.symlink_to(tmp_path/'missing-native-program')
    elif alias_kind == 'mismatch':
        alias.write_bytes(b'\x7fELFother-program')
        alias.chmod(0o700)
    params = _params(tmp_path, program=str(native_program))
    params['_meta']['codex/sandbox-state']['codexLinuxSandboxExe'] = str(alias)
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen',
        lambda *args, **kwargs: pytest.fail('unverified native alias must not launch'))
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', params)
    body = json.loads(result['content'][0]['text'])
    assert result['isError'] and body['status'] == 'known_not_started'
    assert body['reason'] == ('original_sandbox_executable_mismatch' if alias_kind == 'mismatch'
        else 'original_sandbox_executable_unavailable')
    assert str(tmp_path) not in result['content'][0]['text']


def test_workspace_shell_legacy_fallback_rejects_alias_without_canonical_launcher(tmp_path,
        monkeypatch, native_program):
    alias = tmp_path/'codex-linux-sandbox'
    alias.symlink_to(native_program)
    params = _params(tmp_path, program=str(alias))
    params['_meta'].pop('codex/sandbox-launcher')
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen',
        lambda *args, **kwargs: pytest.fail('legacy alias must not launch'))
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', params)
    body = json.loads(result['content'][0]['text'])
    assert body['status'] == 'known_not_started'
    assert body['reason'] == 'original_sandbox_unsupported'
    assert str(tmp_path) not in result['content'][0]['text']


@pytest.mark.parametrize('executable_kind', ['missing', 'dangling', 'non_native', 'non_executable'])
def test_workspace_shell_rejects_unavailable_native_executable_before_launch(tmp_path, monkeypatch,
        native_program, executable_kind):
    if executable_kind == 'missing':
        native_program.unlink()
    elif executable_kind == 'dangling':
        native_program.unlink()
        native_program.symlink_to(tmp_path/'missing-native-program')
    elif executable_kind == 'non_native':
        native_program.write_text('#!/bin/sh\n')
    else:
        native_program.chmod(0o600)
    params = _params(tmp_path, program=str(native_program))
    monkeypatch.setattr(experiment_tool.subprocess, 'Popen',
        lambda *args, **kwargs: pytest.fail('unavailable native program must not launch'))
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', params)
    body = json.loads(result['content'][0]['text'])
    assert body['status'] == 'known_not_started'
    assert body['reason'] == 'original_sandbox_executable_unavailable'
    assert str(tmp_path) not in result['content'][0]['text']


@pytest.mark.parametrize('next_tool', ['exp', 'shell'])
def test_workspace_shell_finished_response_admits_next_call_before_thread_exit(tmp_path, monkeypatch, next_tool):
    reply_sent = threading.Event()
    release = threading.Event()
    workers = []
    real_thread = threading.Thread

    class HeldThread(real_thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

        def run(self):
            super().run()
            if self is workers[0]:
                # Hold the exact window after the original reply is flushed
                # and before its execution thread stops reporting as alive.
                reply_sent.set()
                assert release.wait(3), 'completed worker was not joined'

        def join(self, *args, **kwargs):
            release.set()
            return super().join(*args, **kwargs)

    monkeypatch.setattr(experiment_tool.threading, 'Thread', HeldThread)
    calls = []

    def completed(launcher, params, **kwargs):
        calls.append(params['name'])
        return experiment_tool._text(json.dumps(dict(status='completed')))

    monkeypatch.setattr(experiment_tool, '_shell_call', completed)
    monkeypatch.setattr(experiment_tool, '_call', completed)
    followup = (_params(tmp_path) if next_tool == 'shell' else
        dict(name='exp', arguments=dict(arguments=['query', '--call-id', 'original'])))
    messages = [dict(id='original', method='tools/call', params=_params(tmp_path)),
        dict(id='followup', method='tools/call', params=followup)]

    class Requests:
        index = 0

        def readline(self, bound):
            if self.index == 1:
                assert reply_sent.wait(3), 'original reply was not sent'
                assert workers[0].is_alive()
            if self.index == len(messages):
                return b''
            message = messages[self.index]
            self.index += 1
            return (json.dumps(message)+'\n').encode()

    responses = BytesIO()
    experiment_tool.serve(tmp_path/'work/.task-bin/exp', Requests(), responses, workspace_shell=True)
    replies = [json.loads(row) for row in responses.getvalue().splitlines()]
    assert [row['id'] for row in replies] == ['original', 'followup']
    assert [json.loads(row['result']['content'][0]['text'])['status'] for row in replies] == [
        'completed', 'completed']
    assert calls == ['shell', next_tool]


def _python_launch(monkeypatch, source):
    def launch(launcher, params, *, native_home):
        prelude = 'import os; os.write(2,'+repr(b'private bootstrap path\n'+experiment_tool._SHELL_STARTED)+'); '
        return [sys.executable, '-I', '-c', prelude+source], launcher.parents[2], {}
    monkeypatch.setattr(experiment_tool, '_shell_launch', launch)


@pytest.mark.process_e2e
def test_workspace_shell_keeps_exit_status_and_bounds_each_stream(tmp_path, monkeypatch):
    bound = experiment_tool.SHELL_MAX_OUTPUT_BYTES
    _python_launch(monkeypatch, 'import os; os.write(1,b"a"*200000); '
        'os.write(2,b"b"*200000); raise SystemExit(7)')
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', _params(tmp_path), client_timeout=3)
    body = json.loads(result['content'][0]['text'])
    assert result['isError']
    assert body['returncode'] == 7
    assert body['stdout'] == 'a'*bound and body['stderr'] == 'b'*bound
    assert body['stdout_truncated'] and body['stderr_truncated']


@pytest.mark.process_e2e
def test_workspace_shell_stdin_is_closed(tmp_path, monkeypatch):
    _python_launch(monkeypatch, 'import sys; print(repr(sys.stdin.buffer.read()))')
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', _params(tmp_path), client_timeout=2)
    assert json.loads(result['content'][0]['text'])['stdout'] == "b''\n"


@pytest.mark.process_e2e
@pytest.mark.parametrize('parent_exits', [False, True])
def test_workspace_shell_timeout_kills_children_holding_pipes(tmp_path, monkeypatch, parent_exits):
    marker = tmp_path/'survived'
    child = 'import time,pathlib; time.sleep(.5); pathlib.Path('+repr(str(marker))+').write_text("bad")'
    source = ('import subprocess,sys,time; subprocess.Popen([sys.executable,"-I","-c",'
        +repr(child)+']); '+('raise SystemExit(0)' if parent_exits else 'time.sleep(10)'))
    _python_launch(monkeypatch, source)
    start = time.monotonic()
    result = experiment_tool._shell_call(tmp_path/'work/.task-bin/exp', _params(tmp_path), client_timeout=.1)
    assert time.monotonic()-start < 2
    body = json.loads(result['content'][0]['text'])
    assert body['status'] == 'unknown' and body['reason'] == 'shell_timeout'
    assert 'never replay' in body['note']
    time.sleep(.55)
    assert not marker.exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('stop', ['cancel', 'eof'])
def test_workspace_shell_stdio_cancellation_and_eof_stop_inflight_children(tmp_path, stop):
    started = tmp_path/'started'
    survived = tmp_path/'survived'
    child = ('import time,pathlib; time.sleep(1); pathlib.Path('
        +repr(str(survived))+').write_text("bad")')
    workload = ('import pathlib,subprocess,sys,time; '
        'subprocess.Popen([sys.executable,"-I","-c",'+repr(child)+']); '
        'pathlib.Path('+repr(str(started))+').write_text("ready"); time.sleep(10)')
    # Keep this process test independent of an installed native sandbox. The
    # production transport/reader/worker and process cleanup run unchanged.
    server = ('import pathlib,sys; from scidiscovery.research_loop import experiment_tool as t; '
        't._shell_launch=lambda launcher,params,**kwargs: '
        '([sys.executable,"-I","-c",'+repr(workload)+'],launcher.parents[2],{}); '
        't.serve(pathlib.Path('+repr(str(tmp_path/'work/.task-bin/exp'))+'),'
        'sys.stdin.buffer,sys.stdout.buffer,workspace_shell=True,client_timeout=10)')
    process = subprocess.Popen([sys.executable, '-c', server], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    try:
        request = dict(id='original', method='tools/call', params=_params(tmp_path))
        process.stdin.write((json.dumps(request)+'\n').encode())
        process.stdin.flush()
        deadline = time.monotonic()+3
        while not started.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert started.exists(), 'the original shell did not start'
        if stop == 'cancel':
            requests = [
                dict(method='notifications/cancelled', params=dict(requestId='different')),
                dict(id='overlap', method='tools/call', params=_params(tmp_path)),
                dict(method='notifications/cancelled', params=dict(requestId='original')),
            ]
            process.stdin.write(b''.join((json.dumps(row)+'\n').encode() for row in requests))
            process.stdin.flush()
            # Keep stdin open: the notification itself must stop the call.
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                replies = []
                deadline = time.monotonic()+3
                while len(replies) < 2:
                    assert selector.select(max(0, deadline-time.monotonic())), 'cancellation did not reply'
                    replies.append(json.loads(process.stdout.readline()))
            result = next(row['result'] for row in replies if row['id'] == 'original')
            overlap = next(row['result'] for row in replies if row['id'] == 'overlap')
            assert json.loads(overlap['content'][0]['text'])['status'] == 'known_not_started'
        process.stdin.close()
        process.stdin = None
        stdout, stderr = process.communicate(timeout=3)
        assert process.returncode == 0, stderr.decode(errors='replace')
        if stop == 'eof':
            replies = [json.loads(row) for row in stdout.splitlines()]
            assert len(replies) == 1 and replies[0]['id'] == 'original'
            result = replies[0]['result']
        body = json.loads(result['content'][0]['text'])
        assert body['status'] == 'unknown' and body['reason'] == 'shell_cancelled'
        assert 'never replay' in body['note']
        time.sleep(1.05)
        assert not survived.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=3)
