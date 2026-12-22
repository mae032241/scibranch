"""Codex discovery and preflight boundaries without a native process."""
import os
import subprocess
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import backends, budget_notice, mac_codex, native_app_server


SELECTED = dict(name='alpha', path='/library/alpha/SKILL.md')


@pytest.mark.parametrize('managed', [False, True])
def test_mac_profile_binds_homebrew_without_adding_experiment_access(tmp_path, monkeypatch, managed):
    from scidiscovery.research_loop import experiment_client
    monkeypatch.setattr(backends.sys, 'platform', 'darwin')
    monkeypatch.setenv('PATH', '/private/ambient')
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=backends._native_options({})), schema_transport='prompt')
    args = backend.launch(dict(model='fixture'), tmp_path, tmp_path/'pending', None, 'test')
    launcher = tmp_path/'.task-bin/exp'
    if managed:
        args = backend.experiment_tool_path(args, experiment_client.child_path(launcher))
    executable = tmp_path/'codex'
    executable.touch(mode=0o700)
    flags = mac_codex.permission_flags(tmp_path, (), SimpleNamespace(write_slots=(), protected=(),
        live_readonly=(), inputs=()), executable=executable, network=False)
    scoped, _ = mac_codex.profile_command(args, flags, executable)
    config = native_app_server.invocation(scoped)['config']
    path = config['shell_environment_policy']['set']['PATH'].split(os.pathsep)
    assert '/opt/homebrew/bin' in path and '/private/ambient' not in path
    assert (str(launcher.parent) in path) == managed
    assert 'scid_experiment' not in config.get('mcp_servers', {})


@pytest.mark.parametrize('config', [None, dict(executor='ledger_fixture:command'),
                                  dict(executor='tcad_execution:tcad', configuration={'transport': 'socket'})])
def test_mac_codex_never_injects_an_unbound_experiment_server(config, monkeypatch):
    monkeypatch.setattr(backends.sys, 'platform', 'darwin')
    backend = backends.Codex(dict(native_launcher_argv=['codex'], execution_config=config))
    assert backend.experiment_tool() is None


REPO = dict(SELECTED, enabled=True, scope='repo')
SYSTEM = dict(name='builtin', path='/fixture/skills/.system/builtin/SKILL.md', enabled=True, scope='system')


@pytest.mark.parametrize('mode,network,allowed', [
    ('danger-full-access', False, False), ('danger-full-access', True, False),
    ('read-only', True, False), ('read-only', False, True),
    ('workspace-write', False, True), ('workspace-write', True, True)])
def test_mac_codex_permission_summary_marks_unlaunchable_combinations(monkeypatch, mode, network, allowed):
    monkeypatch.setattr(backends.sys, 'platform', 'darwin')
    settings = backends.configuration('codex', ['codex'], dict(workspace=mode, network=network))
    report = settings['native_permissions']
    assert report == backends.selected(settings).permissions(settings)
    assert report['requested']['network'] is network
    assert report['requested']['workspace'] == mode
    if allowed:
        assert report['effective'] == report['requested']
        assert report['enforcement']['network'] == 'native_sandbox'
        assert 'per-task profile' in report['limitations'][0]
    else:
        assert set(report['effective'].values()) == {None}
        assert set(report['enforcement'].values()) == {'unsupported'}
        assert 'cannot launch' in report['limitations'][0]


@pytest.mark.parametrize('roots', [[], ['/private/hidden-root']])
def test_mac_readonly_permission_summary_rejects_extra_writes(monkeypatch, roots):
    monkeypatch.setattr(backends.sys, 'platform', 'darwin')
    settings = backends.configuration('codex', ['codex'], dict(workspace='read-only', network=False,
        sandbox_workspace_write=dict(writable_roots=roots)))
    report = settings['native_permissions']
    assert report['effective']['workspace'] == (None if roots else 'read-only')
    assert '/private/hidden-root' not in str(report)


@pytest.mark.parametrize('selected,observed', [
    ((), [REPO]),
    ((), [dict(REPO, scope='user')]),
    ((SELECTED,), []),
    ((SELECTED,), [dict(REPO, scope='user')]),
    ((SELECTED,), [REPO, REPO]),
    ((SELECTED,), [REPO, dict(SYSTEM, name='alpha')]),
    ((SELECTED,), [REPO, dict(SYSTEM, scope='user')]),
    ((SELECTED,), [REPO, dict(SYSTEM, scope='repo')]),
])
def test_rejects_unexpected_enabled_skills(tmp_path, monkeypatch, selected, observed):
    row = dict(cwd=str(tmp_path), errors=[], skills=observed)
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *a, **kw: dict(data=[row]))
    with pytest.raises(mac_codex.UnsupportedExecution, match='discover'):
        mac_codex._check_skills([], tmp_path, {}, selected, 5)


@pytest.mark.parametrize('selected', [(), (SELECTED,)])
def test_allows_distinct_system_and_disabled_personal_skills(tmp_path, monkeypatch, selected):
    observed = [SYSTEM, dict(REPO, scope='user', enabled=False)]
    if selected:
        observed.append(REPO)
    row = dict(cwd=str(tmp_path), errors=[], skills=observed)
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *a, **kw: dict(data=[row]))
    mac_codex._check_skills([], tmp_path, {}, selected, 5)


@pytest.mark.parametrize('error', [
    ValueError('Invalid response; stderr=private'),
    ValueError('Native hook inventory RPC error: {"message":"private"}'),
    ValueError('bad token=private\n/private/credentials ' + 'x'*1500),
    subprocess.TimeoutExpired(['codex', 'private'], 5),
])
def test_preflight_diagnostic_is_bounded_and_redacted(error):
    diagnostics = []
    mac_codex.report_preflight(diagnostics.append, error)
    message, = diagnostics
    prefix = b'Budget notice preflight: '
    assert message.startswith(prefix + type(error).__name__.encode() + b': ')
    assert b'private' not in message and len(message) <= len(prefix) + 1025
    assert message.endswith(b'\n') and message.count(b'\n') == 1


@pytest.mark.parametrize('resume', [False, True])
def test_retained_exec_releases_view_on_unselected_personal_skill(tmp_path, monkeypatch, resume):
    from scidiscovery.research_loop import turn_input
    root = tmp_path.resolve()
    home, work, program = root / 'home', root / 'task', root / 'codex'
    home.mkdir()
    work.mkdir()
    program.touch(mode=0o700)
    backend = backends.Codex(dict(native_launcher_argv=[str(program)]), schema_transport='prompt')
    profile = dict(model='fixture')
    args = backend.launch(profile, work, root / 'pending', None, 'fixture')
    if resume:
        args, _ = backend.resume(args, profile, work, root / 'pending', None, dict(thread_id='old'))
    flags = mac_codex.permission_flags(work, (), SimpleNamespace(write_slots=(), protected=(),
        live_readonly=(), inputs=()), executable=program, network=False)
    released = []
    monkeypatch.setattr(mac_codex, 'prepare', lambda *a, **kw: flags)
    monkeypatch.setattr(mac_codex.mac_input_view, 'retire', lambda *paths: released.append(paths))
    monkeypatch.setenv(turn_input.ENV, 'private')
    def inventory(argv, cwd, env, *, method, **kwargs):
        assert cwd == work and env['PATH'].split(os.pathsep)[0] == str(program.parent)
        if method == 'config/read':
            return dict(config=dict(mcp_servers={'foreign': {}}))
        assert method == 'skills/list' and 'mcp_servers.foreign.enabled=false' in argv
        assert argv[0] == str(program) and argv[-2:] == ['app-server', '--stdio']
        assert 'resume' not in argv and '--dangerously-bypass-hook-trust' not in argv
        assert env['CODEX_HOME'] == str(home) and turn_input.ENV not in env
        return dict(data=[dict(cwd=str(work), errors=[], skills=[dict(REPO, scope='user')])])
    monkeypatch.setattr(budget_notice, '_metadata_request', inventory)
    with pytest.raises(mac_codex.UnsupportedExecution, match='discover'):
        mac_codex.launch_facts(backend, dict(root=root, work=work, job={}), home=home,
            args=args, code_mounts=[], context=SimpleNamespace(remaining_seconds=lambda: 10))
    assert released == [(root, work)]


def test_capacity_counts_utf8_and_environment_without_disclosing_either(tmp_path, monkeypatch):
    args = ['codex', '路径']
    env = {'PRIVATE': 'secret'}
    limit = len('codex\0路径\0PRIVATE=secret\0'.encode())
    import struct
    limit += 16384 + 5 * struct.calcsize('P')
    monkeypatch.setattr(mac_codex.os, 'sysconf', lambda key: 16384 if key == 'SC_PAGESIZE' else limit)
    mac_codex._check_capacity(args, env)
    limit -= 1
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *a, **kw: pytest.fail('oversized launch'))
    with pytest.raises(mac_codex.UnsupportedExecution, match='launch limit') as error:
        mac_codex._check_skills(args, tmp_path, env, (), 5)
    assert '路径' not in str(error.value) and 'secret' not in str(error.value)


def test_home_accepts_reasoning_preference_but_rejects_unrestricted_sandbox(tmp_path):
    home = tmp_path.resolve()
    config = home / 'config.toml'
    config.write_text('model_reasoning_effort="high"\nsandbox_mode="read-only"')
    mac_codex._check_home(home)
    with pytest.raises(mac_codex.UnsupportedExecution, match='undeclared model_reasoning_effort'):
        mac_codex._check_home(home, overrides={})
    mac_codex._check_home(home, overrides={'model_reasoning_effort': 'low'})
    config.write_text('service_tier="fast"')
    with pytest.raises(mac_codex.UnsupportedExecution, match='undeclared service_tier'):
        mac_codex._check_home(home, overrides={})
    config.write_text('sandbox_mode="danger-full-access"')
    with pytest.raises(mac_codex.UnsupportedExecution, match='config.toml'):
        mac_codex._check_home(home)


def test_home_accepts_desktop_conversation_detail_mode(tmp_path):
    home = tmp_path.resolve()
    (home / 'config.toml').write_text('[desktop]\nconversationDetailMode="fixture"')
    mac_codex._check_home(home, overrides={})


@pytest.mark.parametrize('config', [
    'desktop="fixture"',
    '[desktop]\nconversationDetailMode=true',
    '[desktop]\nconversationDetailMode="fixture"\nsandbox_mode="danger-full-access"',
    'sandbox_mode="danger-full-access"\n[desktop]\nconversationDetailMode="fixture"',
])
def test_home_rejects_unsupported_settings_with_desktop(tmp_path, config):
    home = tmp_path.resolve()
    (home / 'config.toml').write_text(config)
    with pytest.raises(mac_codex.UnsupportedExecution, match='Unsupported inherited settings') as error:
        mac_codex._check_home(home, overrides={})
    assert 'fixture' not in str(error.value)


@pytest.mark.parametrize('resume', [False, True])
def test_codex_unicode_overrides_are_literal_utf8_toml(tmp_path, resume):
    backend = backends.Codex(dict(native_launcher_argv=['codex'],
        native_options=backends._native_options({})), schema_transport='prompt')
    instruction = '复核🧪' * 2048 + '\x7f'
    path = '/路径/🧪'
    profile = dict(model='fixture')
    args = backend.launch(profile, tmp_path, tmp_path / 'pending', None, instruction)
    args = backend.experiment_tool_path(args, path)
    if resume:
        args, _ = backend.resume(args, profile, tmp_path, tmp_path / 'pending', None, dict(thread_id='old'))
    config = native_app_server.invocation(args)['config']
    assert config['developer_instructions'] == instruction
    assert config['shell_environment_policy']['set']['PATH'] == path
    parameter, = [item for item in args if item.startswith('developer_instructions=')]
    assert len(parameter.encode()) < len(instruction.encode()) + 40
