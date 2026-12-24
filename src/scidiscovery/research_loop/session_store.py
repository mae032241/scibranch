"""Private scientific sessions. Authentication stays with the original CLI."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import uuid


def directory():
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    if not state.is_absolute():
        raise ValueError('Scientific session storage requires an absolute XDG_STATE_HOME')
    return state.resolve()/'scidiscovery/sessions'


def freeze(settings, *, previous, fork, root, public):
    """Resolve storage once at preparation, preserving accepted bindings on edits."""
    from . import backends
    rows = [settings, *settings.get('role_backends', {}).values()]
    codex = [row for row in rows if row['native_backend'] == 'codex' and backends.selected(row).standard]
    pi = any(row['native_backend'] == 'pi' for row in rows)
    if not (codex or pi):
        return
    prior = previous or {}
    previous_path = prior.get('pi_session_root') or (prior.get('codex_store') or {}).get('home')
    base = Path(previous_path).parent.parent if previous_path else directory()
    if pi:
        inherited = None if fork else prior.get('pi_session_root')
        settings['pi_session_root'] = inherited or str(base/'pi'/uuid.uuid4().hex)
    if codex:
        store = prior.get('codex_store')
        if store is None:
            configured = (codex[0].get('resume_policy') or {}).get('native_home')
            original = Path(configured) if configured else backends.Codex.default_home()
            if not original.is_absolute():
                raise ValueError('Codex requires an absolute login home')
            login = original.resolve()
            key = hashlib.sha256(os.fsencode(login)).hexdigest()[:24]
            store = dict(login=str(login), home=str(base/'codex'/key))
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
    home, login = Path(store['home']), Path(store['login'])
    if overlaps(home, login):
        raise ValueError('Codex login and scientific history must be separate')
    private_directory(home)
    if (home/'config.toml').is_symlink():
        raise ValueError('Codex scientific configuration must not redirect to another home')
    # Keep login rotation and the CLI's interprocess locks on the same files.
    # No credential bytes, user config, plugins or history are copied.
    for name in ('auth.json', 'auth.lock', 'auth.json.lock', 'requirements.toml', 'managed_config.toml'):
        original, link = login/name, home/name
        if name.endswith('.toml') and not os.path.lexists(original) and not os.path.lexists(link):
            continue
        try:
            link.symlink_to(original)
        except FileExistsError:
            if not link.is_symlink() or link.readlink() != original:
                raise ValueError('Codex login or policy binding changed') from None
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
