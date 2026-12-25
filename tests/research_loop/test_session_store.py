"""Scientific history and login stay separate. All homes here are disposable."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

from scidiscovery.research_loop import backends, public_output, session_store


def prepare(tmp_path, monkeypatch, *, previous=None, login='personal', fork=False):
    source = tmp_path/login
    source.mkdir(exist_ok=True)
    monkeypatch.setenv('CODEX_HOME', str(source))
    state = tmp_path/'persistent'
    monkeypatch.setenv('XDG_STATE_HOME', str(state))
    settings = dict(native_backend='codex', native_launcher_argv=['codex'],
                    resume_policy=dict(output_only=True, native_home=str(source)),
                    role_backends={'H': dict(native_backend='pi', native_launcher_argv=['pi'])})
    session_store.freeze(settings, previous=previous, fork=fork, root=tmp_path/'instance', public=tmp_path/'public')
    return settings, source


def test_scientific_store_is_persistent_and_backend_specific(tmp_path, monkeypatch):
    settings, source = prepare(tmp_path, monkeypatch)
    store = settings['codex_store']
    target = Path(store['home'])
    assert not target.exists()
    assert target == tmp_path/'persistent/scidiscovery/sessions/codex'
    assert settings['resume_policy']['native_home'] == str(target)
    assert not (tmp_path/'instance').exists()
    assert settings['pi_session_root'] != store['home']
    again, _ = prepare(tmp_path, monkeypatch)
    assert again['codex_store'] == store
    assert again['pi_session_root'] != settings['pi_session_root']
    other, _ = prepare(tmp_path, monkeypatch, login='another-login')
    assert other['codex_store']['home'] == store['home']
    assert other['codex_store']['login'] != store['login']
    updated, _ = prepare(tmp_path, monkeypatch, previous=settings, login='another-login')
    assert updated['codex_store'] == store
    assert updated['pi_session_root'] == settings['pi_session_root']
    child, _ = prepare(tmp_path, monkeypatch, previous=settings, fork=True)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'elsewhere'))
    session_store.freeze(child, previous=settings, fork=True, root=tmp_path/'fork', public=tmp_path/'public')
    assert Path(child['pi_session_root']).parent.parent == target.parent
    codex_only = dict(codex_store=store)
    session_store.freeze(child, previous=codex_only, fork=True, root=tmp_path/'fork', public=tmp_path/'public')
    assert Path(child['pi_session_root']).parent == target.parent/'pi'
    assert child['pi_session_root'] != settings['pi_session_root']
    assert child['codex_store'] == store
    clean = public_output.cleaner(tmp_path/'instance', settings)
    for path in (str(source), str(target), settings['pi_session_root']):
        assert path not in clean(path)
    original = dict(sessions='personal history', **{'config.toml':'personal', 'auth.json':'synthetic login'})
    for name, content in original.items():
        (source/name).write_text(content)
    (source/'requirements.toml').write_text('# managed policy')
    home = session_store.prepare_codex(store)
    assert home == session_store.prepare_codex(store)
    assert (home.stat().st_mode & 0o777) == 0o700
    assert (home/'requirements.toml').samefile(source/'requirements.toml')
    assert not any(os.path.lexists(home/name) for name in ('auth.json','auth.lock','auth.json.lock','config.toml'))
    (home/'auth.json').write_text('independent fixture')
    (source/'auth.json').write_text('refresh personal')
    assert session_store.prepare_codex(store) == home
    assert (home/'auth.json').read_text() == 'independent fixture'
    (home/'sessions/test').write_text('research')
    assert (source/'sessions').read_text() == 'personal history'
    backend = backends.selected(settings)
    env = dict(CODEX_HOME=str(source), CODEX_SQLITE_HOME=str(source), CODEX_ROLLOUT_TRACE_ROOT=str(source))
    backend.apply_home(env, target, isolated=False)
    assert env == dict(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home))
    assert backend.actual_home(env, tmp_path, home, isolated=False) == home
    with pytest.raises(ValueError, match='changed'):
        backend.apply_home(env, source, isolated=True)


@pytest.mark.parametrize('platform,mode', [('darwin','file'), ('linux','file')])
@pytest.mark.parametrize('options,suffix', [([], []), (['--status'], ['status']),
                                             (['--device-auth'], ['--device-auth'])])
def test_research_login_matches_launch_and_resume(tmp_path, monkeypatch, platform, mode, options, suffix):
    from scidiscovery.research_loop import cli, native_app_server
    monkeypatch.setattr(session_store, 'sys', SimpleNamespace(platform=platform, stderr=sys.stderr))
    settings, source = prepare(tmp_path, monkeypatch)
    store = settings['codex_store']
    assert store['credentials'] == mode
    override = f'cli_auth_credentials_store="{mode}"'
    home = Path(store['home'])
    home.mkdir(mode=0o700, parents=True)
    old = home/'0123456789abcdef01234567'
    old.mkdir()
    (old/'auth.json').symlink_to(source/'auth.json')
    captured = []
    def login(command, *, env):
        captured.append((command, env))
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(subprocess, 'run', login)
    overrides = ('CODEX_ACCESS_TOKEN','OPENAI_API_KEY','CODEX_API_KEY','OPENAI_IDENTITY_TOKEN_FILE',
                 'OPENAI_FEDERATION_RULE_ID','OPENAI_WORKLOAD_IDENTITY_CONTEXT','CODEX_ROLLOUT_TRACE_ROOT')
    for key in overrides:
        monkeypatch.setenv(key, 'synthetic')
    if options:
        monkeypatch.setenv('CODEX_HOME', str(tmp_path/'other'))
        options = [*options, '--native-home', str(source)]
    assert cli.main(['codex-login', *options]) == 0
    (args, env), = captured
    assert args == ['codex','-C',str(home),'-c',override,'login',*suffix]
    assert env['CODEX_HOME'] == env['CODEX_SQLITE_HOME'] == str(home)
    assert not set(overrides).intersection(env)
    assert (old/'auth.json').is_symlink() and not os.path.lexists(home/'auth.json')
    assert not list(source.iterdir())
    backend = backends.selected(dict(settings, native_options=backends._native_options({})))
    work = tmp_path/'work'
    profile = dict(model='fixture')
    args = backend.launch(profile, work, work/'output', work/'schema', 'fixture')
    resumed, _ = backend.resume(args, profile, work, work/'output', work/'schema', dict(thread_id='fixture'))
    for argv in (args,resumed):
        assert argv.count(override) == 1
        assert native_app_server.invocation(argv)['config']['cli_auth_credentials_store'] == mode
        assert override in backend.hook_inventory_args(argv, work)
    runtime = dict(os.environ)
    backend.apply_home(runtime, home, isolated=False)
    assert not set(overrides).intersection(runtime)
    assert runtime['CODEX_HOME'] == env['CODEX_HOME']


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_explicit_login_choice_only_changes_new_instances_on_success(tmp_path, monkeypatch, platform):
    from scidiscovery.research_loop import cli
    monkeypatch.setattr(session_store, 'sys', SimpleNamespace(platform=platform, stderr=sys.stderr))
    selected = 'keyring'
    original, _ = prepare(tmp_path, monkeypatch)
    prior = original['codex_store']
    home = session_store.prepare_codex(prior)
    history = home/'sessions/fixture.jsonl'
    history.write_text('original session')
    attempts = []
    def run(command, *, env):
        attempts.append((command, env['CODEX_HOME']))
        return subprocess.CompletedProcess(command, 1 if len(attempts) == 1 else 0)
    monkeypatch.setattr(subprocess, 'run', run)
    args = ['codex-login', '--store', selected]
    assert cli.main(args) == 1
    assert cli.main([*args, '--status']) == 0
    assert session_store.codex_store(session_store.directory()) == prior
    assert cli.main(args) == 0
    assert cli.main(['codex-login','--status']) == 0
    current, _ = prepare(tmp_path, monkeypatch)
    store = current['codex_store']
    assert store['credentials'] == selected and store['home'] == prior['home']
    assert all(home == store['home'] and f'cli_auth_credentials_store="{selected}"' in command
               for command, home in attempts)
    marker = home/'credentials.store'
    assert marker.read_text().strip() == selected and marker.stat().st_mode & 0o777 == 0o600
    updated, _ = prepare(tmp_path, monkeypatch, previous=original)
    assert updated['codex_store'] == prior
    from scidiscovery.research_loop import configuration_form
    draft = configuration_form.blank(base=tmp_path)
    (home/'models_cache.json').write_text(json.dumps(dict(models=[dict(slug='shared-model')])))
    assert configuration_form.load_catalogs(draft)['codex']['models'][0]['id'] == 'shared-model'
    frozen = configuration_form.load_catalogs(draft, codex_store=prior)
    assert frozen['codex']['models'][0]['id'] == 'shared-model'
    other, _ = prepare(tmp_path, monkeypatch, login='unrelated')
    assert other['codex_store']['credentials'] == selected
    assert other['codex_store']['home'] == str(home)
    monkeypatch.setenv('CODEX_HOME', prior['login'])
    assert cli.main(['codex-login', '--store', 'file']) == 0
    assert session_store.codex_store(session_store.directory()) == prior
    retained, _ = prepare(tmp_path, monkeypatch, previous=current)
    assert retained['codex_store'] == store
    assert history.read_text() == 'original session'


def test_old_shared_store_is_rejected_without_touching_credentials(tmp_path):
    old = tmp_path/'shared'
    with pytest.raises(ValueError, match='independent'):
        session_store.prepare_codex(dict(login=str(tmp_path/'personal'),home=str(old)))
    assert not old.exists()


@pytest.mark.parametrize('backend', ['codex', 'pi'])
def test_unbound_legacy_launch_never_writes_personal_history(tmp_path, backend):
    adapter = SimpleNamespace(name=backend, standard=True)
    with pytest.raises(ValueError, match='new instance'):
        session_store.prepare_launch(adapter, {}, tmp_path/'personal')
    assert not (tmp_path/'personal').exists()


def test_pi_rejects_login_inside_shared_history_before_creation(tmp_path, monkeypatch):
    settings, _ = prepare(tmp_path, monkeypatch)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(session_store.directory()/'pi/login'))
    with pytest.raises(ValueError, match='Pi login'):
        session_store.prepare_launch(SimpleNamespace(name='pi'), settings, Path(settings['pi_session_root'])/'001')
    assert not session_store.directory().exists()


@pytest.mark.parametrize('name', ['auth.json', 'auth.lock', 'auth.json.lock', 'config.toml', 'sessions', 'archived_sessions'])
def test_private_store_rejects_replaced_links(tmp_path, monkeypatch, name):
    settings, source = prepare(tmp_path, monkeypatch)
    home = Path(settings['codex_store']['home'])
    home.mkdir(mode=0o700, parents=True)
    (home/name).symlink_to(source)
    with pytest.raises(ValueError):
        session_store.prepare_codex(settings['codex_store'])
    assert not list(source.iterdir())


def test_login_rejects_shared_credential_inode(tmp_path, monkeypatch):
    settings, source = prepare(tmp_path, monkeypatch)
    store = settings['codex_store']
    home = session_store.prepare_codex(store)
    (source/'auth.json').write_text('fixture')
    (home/'auth.json').hardlink_to(source/'auth.json')
    with pytest.raises(ValueError, match='private regular files'):
        session_store.login_command(store, status=False)
    assert (source/'auth.json').read_text() == 'fixture'


@pytest.mark.parametrize('kind', ['project', 'public', 'instance', 'login', 'writable'])
def test_persistent_sessions_cannot_overlap_exposed_roots(tmp_path, monkeypatch, kind):
    settings, _ = prepare(tmp_path, monkeypatch)
    base = session_store.directory()
    if kind == 'project':
        settings['project'] = dict(base_root=str(base.parent))
    if kind == 'login':
        settings['codex_store']['login'] = str(base/'other')
    if kind == 'writable':
        settings['native_options'] = dict(sandbox_workspace_write=dict(writable_roots=[str(base/'pi')]))
    with pytest.raises(ValueError, match='overlaps'):
        session_store.freeze(settings, previous=settings, fork=False,
            root=base if kind == 'instance' else tmp_path/'root',
            public=base if kind == 'public' else tmp_path/'public')
    assert not base.exists()


def test_mac_session_paths_use_host_collision_keys(tmp_path, monkeypatch):
    settings, _ = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, 'platform', 'darwin')
    alias = Path('/System/Volumes/Data')/str(session_store.directory()).lstrip('/').upper()
    with pytest.raises(ValueError, match='overlaps'):
        session_store.freeze(settings, previous=settings, fork=False, root=alias, public=tmp_path/'public')


@pytest.mark.process_e2e
@pytest.mark.skipif(not shutil.which('codex'), reason='Requires installed Codex CLI')
@pytest.mark.parametrize('mode', ['keyring', 'file'] if sys.platform == 'darwin' else ['file'])
def test_installed_codex_separates_history_and_resumes_without_model(tmp_path, monkeypatch, mode):
    cli = shutil.which('codex')
    settings, source = prepare(tmp_path, monkeypatch)
    settings['codex_store'], _ = session_store._codex_selection(session_store.directory(), source, mode)
    home = session_store.prepare_codex(settings['codex_store'])
    work = tmp_path/'work'
    work.mkdir()
    marker = source/'personal-marker'
    marker.write_text('personal')
    node = shutil.which('node')
    path = os.defpath + (os.pathsep + str(Path(node).absolute().parent) if node else '')
    env = dict(HOME=str(tmp_path), PATH=path, CODEX_HOME=str(source), CODEX_SQLITE_HOME=str(source))
    backends.selected(settings).apply_home(env, home, isolated=True)

    flags = session_store.credential_args(settings['codex_store'])
    def run(thread=None, *, options=flags):
        with subprocess.Popen([cli, *options, '-c', 'features.plugins=false', '-c', 'features.apps=false',
                               'app-server', '--stdio'], env=env, cwd=work,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            timer = threading.Timer(15, proc.kill)
            timer.start()
            def send(method, params, number=None):
                request = dict(method=method, params=params)
                if number is not None:
                    request['id'] = number
                proc.stdin.write(json.dumps(request)+'\n')
                proc.stdin.flush()
                if number is not None:
                    result = next(item for item in map(json.loads, proc.stdout) if item.get('id') == number)
                    assert 'result' in result, result.get('error')
                    return result['result']
            try:
                send('initialize', dict(clientInfo=dict(name='scid-offline', version='1'),
                                        capabilities=dict(experimentalApi=True)), 1)
                send('initialized', {})
                if thread:
                    return send('thread/resume', dict(threadId=thread, cwd=str(work)), 2)['thread']['id']
                key = send('thread/start', dict(cwd=str(work), approvalPolicy='never'), 2)['thread']['id']
                item = dict(type='message', role='user', content=[dict(type='input_text', text='offline fixture')])
                send('thread/inject_items', dict(threadId=key, items=[item]), 3)
                return key
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                timer.cancel()

    key = run()
    assert run(key) == key
    if sys.platform == 'darwin':
        other = 'file' if mode == 'keyring' else 'keyring'
        switched, _ = session_store._codex_selection(session_store.directory(), source, other)
        assert session_store.prepare_codex(switched) == home
        assert run(key, options=session_store.credential_args(switched)) == key
    database, = home.glob('state_*.sqlite')
    with sqlite3.connect(database.as_uri()+'?mode=ro', uri=True) as connection:
        path, = connection.execute('SELECT rollout_path FROM threads WHERE id=?', (key,)).fetchone()
    assert Path(path).is_relative_to(home/'sessions') and Path(path).is_file()
    assert not (source/'sessions').exists() and not list(source.glob('*.sqlite*'))
    assert marker.read_text() == 'personal'

    def login_status():
        return subprocess.run([cli, *flags, 'login', 'status'], env=env, cwd=work,
                              capture_output=True, timeout=10).returncode
    assert login_status() != 0
    (source/'auth.json').write_text(json.dumps(dict(auth_mode='apikey', OPENAI_API_KEY='synthetic-test-only')))
    assert login_status() != 0
    if mode == 'file':
        (home/'auth.json').write_text(json.dumps(dict(auth_mode='apikey', OPENAI_API_KEY='scientific-fixture')))
        assert login_status() == 0
    else:
        assert not os.path.lexists(home/'auth.json')


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS Pi host')
def test_installed_pi_session_home_before_prompt(tmp_path, monkeypatch):
    from scripts.acceptance import mac_pi_worker
    from test_pi_backend_v2 import configure_installed_pi_fixture
    if not shutil.which('pi'):
        pytest.skip('Requires installed Pi')
    agent = tmp_path/'login'
    agent.mkdir(mode=0o700)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    monkeypatch.setenv('PI_OFFLINE', '1')
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'state'))
    configure_installed_pi_fixture(agent, 'http://127.0.0.1:1/v1')
    mac_pi_worker.check(tmp_path, 'fixture/exact-model')
    store, = (tmp_path/'state/scidiscovery/sessions/pi').iterdir()
    assert (store/'001/sessions').is_dir()
    assert not (tmp_path/'instance/native-homes').exists()
    assert not list((agent/'sessions').glob('*'))
