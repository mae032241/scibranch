"""Private UI navigation catalogs and bounded workspace layout observations."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile


DISCOVERY_LIMIT = 4096


def discover(root, *, limit=DISCOVERY_LIMIT):
    """Observe supported layouts below one workspace, without accepting settings.

    Enumerate only the workspace and exact ``trials`` directories beneath it or
    an immediate child. All other paths are fixed layout suffixes. One shared
    bound counts directory entries and metadata probes; partial results always
    carry an explicit diagnostic. Symlinks and hidden children are not followed.
    """
    root = Path(root)
    if type(limit) is not int or limit <= 0:
        raise ValueError('Workspace discovery requires a positive observation limit')
    roots, errors, modes, seen = [], [], {}, set()
    remaining = limit

    class Truncated(Exception):
        pass

    def observe():
        nonlocal remaining
        if not remaining:
            raise Truncated
        remaining -= 1

    def mode(path):
        if path not in modes:
            observe()
            try:
                modes[path] = path.lstat().st_mode
            except FileNotFoundError:
                modes[path] = 0
            except OSError as error:
                errors.append(f'{path}: {type(error).__name__}: {error}')
                modes[path] = 0
        return modes[path]

    def directory(path):
        return stat.S_ISDIR(mode(path))

    def suffix(parent, *parts):
        for part in parts:
            parent = parent / part
            if not directory(parent):
                return None
        return parent

    def candidate(path):
        if path is not None and path not in seen:
            seen.add(path)
            if directory(path) and stat.S_ISREG(mode(path / 'settings.json')):
                roots.append(path)

    def children(path):
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    observe()
                    if not entry.name.startswith('.'):
                        selected = path / entry.name
                        if directory(selected):
                            yield selected
        except OSError as error:
            errors.append(f'{path}: {type(error).__name__}: {error}')

    def trial_instance(trial):
        candidate(suffix(trial, 'agent', 'scidiscovery-host', 'instance'))

    def trials(parent):
        selected = suffix(parent, 'trials')
        if selected is not None:
            for trial in children(selected):
                trial_instance(trial)

    try:
        if not root.is_absolute() or root.resolve() != root or not directory(root):
            raise ValueError('Workspace discovery requires an existing canonical directory without a symlink')
        candidate(suffix(root, 'instance'))
        trial_instance(root)
        trials(root)
        for child in children(root):
            candidate(child)
            candidate(suffix(child, 'instance'))
            trial_instance(child)
            if child.name != 'trials':
                trials(child)
    except Truncated:
        errors.append(f'Workspace instance discovery truncated after {limit} observations; '
                      'the instance list is incomplete. Select a narrower workspace or open an exact instance root.')
    return roots, errors


def _directory(root, *, create=False):
    root = Path(root)
    if root.resolve() != root or not root.is_dir():
        raise ValueError('Workspace catalog requires its existing canonical directory')
    directory = root / '.scid-ui'
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if directory.exists() or directory.is_symlink():
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('Unsafe workspace catalog directory')
    return directory


def _private(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('Unsafe workspace catalog file')


def _name(kind):
    if kind not in {'instances', 'workspaces'}:
        raise ValueError('Unknown UI catalog')
    return kind + '.json'


def load(root, kind):
    """Read only this named registry. Bad entries are isolated by the UI owner."""
    path = _directory(root) / _name(kind)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(descriptor, 'rb') as source:
        info = os.fstat(source.fileno())
        _private(info)
        value = json.load(source)
    if (not isinstance(value, dict) or set(value) != {'version', kind}
            or type(value['version']) is not int or value['version'] != 1
            or not isinstance(value[kind], list)):
        raise ValueError('Unsupported workspace catalog; no migration')
    return value[kind]


def record(value, kind):
    fields = {'root', 'goal_id'} if kind == 'instances' else {'root'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError('Invalid UI catalog entry')
    if not isinstance(value['root'], str) or not value['root']:
        raise ValueError('UI catalog requires an explicit canonical root')
    root = Path(value['root'])
    if not root.is_absolute() or str(root) != value['root'] or root.resolve() != root:
        raise ValueError('UI catalog root has changed or is not canonical')
    if kind == 'instances' and (not isinstance(value['goal_id'], str) or not value['goal_id']):
        raise ValueError('UI catalog requires an exact instance identity')
    return root


@contextmanager
def _locked(directory):
    descriptor = os.open(directory / 'catalog.lock',
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        _private(os.fstat(descriptor))
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def remember(root, kind, value, *, remove=False):
    """Atomically update one explicit root without replacing another identity."""
    record(value, kind)
    directory = _directory(root, create=True)
    with _locked(directory):
        rows = load(root, kind)
        existing = next((item for item in rows if isinstance(item, dict)
                         and item.get('root') == value['root']), None)
        if existing is not None and existing != value:
            raise ValueError('Registered instance identity changed; refusing to rebind its root')
        rows = [item for item in rows if not (isinstance(item, dict) and item.get('root') == value['root'])]
        if not remove:
            rows.append(value)
        descriptor, temporary = tempfile.mkstemp(prefix='.catalog-', dir=directory)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as target:
                json.dump(dict(version=1, **{kind: rows}), target, ensure_ascii=False)
                target.write('\n'); target.flush(); os.fsync(target.fileno())
            os.replace(temporary, directory / _name(kind))
            directory_fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(temporary).unlink(missing_ok=True)
