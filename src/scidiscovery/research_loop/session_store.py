"""Private scientific sessions and independent, CLI-managed authentication."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import uuid


def directory():
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    if not state.is_absolute():
        raise ValueError('Scientific session storage requires an absolute XDG_STATE_HOME')
    return state.resolve()/'scidiscovery/sessions'


CREDENTIAL_STORES = ('file', 'keyring')


def _bound_credentials(store):
    mode = store.get('credentials')
    if mode not in CREDENTIAL_STORES:
        raise ValueError('Prepare a new instance with independent Codex authentication')
    return mode


def _preferred_store(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 'file'
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 16:
        raise ValueError('Invalid research credential store preference')
    return path.read_text(encoding='ascii').strip()


def codex_home(base):
    return base/'codex'


def _codex_selection(base, configured, credentials):
    """One research home. The source supplies managed policies only."""
    from .backends import Codex
    original = Path(configured) if configured else Codex.default_home()
    if not original.is_absolute():
        raise ValueError('Codex requires an absolute profile directory')
    source = original.resolve()
    if overlaps(base, source):
        raise ValueError('Codex profile overlaps private session storage')
    home = codex_home(base)
    preference = home/'credentials.store'
    if credentials is None:
        credentials = _preferred_store(preference)
    if credentials not in CREDENTIAL_STORES:
        raise ValueError('Select a research credential store with codex-login --store')
    return dict(login=str(source), home=str(home), credentials=credentials), preference


def codex_store(base, configured=None):
    store, _ = _codex_selection(base, configured, None)
    return store


def codex_login(*, native_home, status, device_auth, credentials):
    """Codex owns the terminal. Persist just the mode, only after successful login."""
    from . import atomic_files
    store, preference = _codex_selection(directory(), native_home, credentials)
    command, env = login_command(store, status=status, device_auth=device_auth)
    print('SciBranch Codex (' + store['credentials'] + ')', file=sys.stderr, flush=True)
    result = subprocess.run(command, env=env)
    if result.returncode == 0 and not status and credentials is not None:
        atomic_files.replace_bytes(preference, (credentials + '\n').encode('ascii'))
    return result.returncode


def credential_args(store):
    return ['-c', 'cli_auth_credentials_store="' + _bound_credentials(store) + '"']


def apply_codex_environment(env, home):
    # Ambient authentication can take precedence over the selected CLI store.
    for name in ('CODEX_ACCESS_TOKEN', 'CODEX_API_KEY', 'OPENAI_API_KEY',
                 'OPENAI_FEDERATION_RULE_ID', 'OPENAI_IDENTITY_TOKEN_FILE',
                 'OPENAI_WORKLOAD_IDENTITY_CONTEXT', 'CODEX_ROLLOUT_TRACE_ROOT'):
        env.pop(name, None)
    env.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home))


def login_command(store, *, status, device_auth=False):
    """Select the same profile and native credential store as research launches."""
    home = prepare_codex(store)
    env = os.environ.copy()
    apply_codex_environment(env, home)
    argv = ['codex', '-C', str(home), *credential_args(store), 'login']
    if status:
        argv.append('status')
    elif device_auth:
        argv.append('--device-auth')
    return argv, env


def freeze(settings, *, previous, fork, root, public):
    """Resolve storage once at preparation, preserving accepted bindings on edits."""
    from . import backends
    rows = [settings, *settings.get('role_backends', {}).values()]
    codex = [row for row in rows if row['native_backend'] == 'codex' and backends.selected(row).standard]
    pi = any(row['native_backend'] == 'pi' for row in rows)
    if not (codex or pi):
        return
    prior = previous or {}
    if prior.get('pi_session_root'):
        base = Path(prior['pi_session_root']).parent.parent
    elif prior.get('codex_store'):
        base = Path(prior['codex_store']['home']).parent
    else:
        base = directory()
    if pi:
        inherited = None if fork else prior.get('pi_session_root')
        settings['pi_session_root'] = inherited or str(base/'pi'/uuid.uuid4().hex)
    if codex:
        store = prior.get('codex_store')
        if store is None:
            configured = (codex[0].get('resume_policy') or {}).get('native_home')
            store = codex_store(base, configured)
        else:
            _bound_credentials(store)
        settings['codex_store'] = store
        for row in codex:
            policy = row.get('resume_policy')
            if policy and policy.get('output_only'):
                policy['native_home'] = store['home']
    protected = [root, public]
    if settings.get('project'):
        protected.append(Path(settings['project']['base_root']))
    if codex:
        protected.append(Path(store['login']))
    for row in rows:
        extra = (row.get('native_options') or {}).get('sandbox_workspace_write', {})
        protected.extend(Path(p).resolve() for p in extra.get('writable_roots', []))
    if any(overlaps(base, path) for path in protected):
        raise ValueError('Private session storage overlaps inputs, writable roots or login')


def overlaps(left, right):
    if sys.platform == 'darwin':
        from .mac_paths import collision_key
        left, right = collision_key(left), collision_key(right)
    return left.is_relative_to(right) or right.is_relative_to(left)


def private_directory(path):
    """Reject substitutions before populating a persistent runtime directory."""
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Private session path must be canonical')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('Private session directory must be owner-only')


def prepare_codex(store):
    _bound_credentials(store)
    home, source = Path(store['home']), Path(store['login'])
    if overlaps(home, source):
        raise ValueError('Codex profile and scientific history must be separate')
    private_directory(home)
    for name in ('auth.json', 'auth.lock', 'auth.json.lock', 'config.toml'):
        try:
            info = (home/name).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Codex scientific authentication and configuration require private regular files')
    # Preserve only managed policy bindings, including restrictions on sign-in.
    for name in ('requirements.toml', 'managed_config.toml'):
        original, link = source/name, home/name
        if not os.path.lexists(original) and not os.path.lexists(link):
            continue
        try:
            link.symlink_to(original)
        except FileExistsError:
            if not link.is_symlink() or link.readlink() != original:
                raise ValueError('Codex managed policy binding changed') from None
    for name in ('sessions', 'archived_sessions'):
        private_directory(home/name)
    return home


def prepare_launch(backend, settings, home):
    """Materialize only the selected role's store before a native launch."""
    if backend.name == 'codex' and backend.standard:
        if 'codex_store' not in settings:
            raise ValueError('Prepare a new instance with a private Codex session store')
        prepare_codex(settings['codex_store'])
    elif backend.name == 'pi':
        if 'pi_session_root' not in settings:
            raise ValueError('Prepare a new instance with a private Pi session store')
        from .pi_namespace import agent_directory
        root = Path(settings['pi_session_root'])
        login = agent_directory().resolve()
        if overlaps(root.parent.parent, login):
            raise ValueError('Pi login and scientific history must be separate')
        private_directory(root)
        private_directory(home)
    else:
        home.mkdir(parents=True, exist_ok=True)
