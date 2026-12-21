"""Isolated delivery of exact managed results to an explicitly configured directory.

This adapter confirms local directory delivery only. It makes no external service,
scientific audit, smoke, or goal completion claim.
"""
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import traceback
import unicodedata


PREFLIGHT_FAILED = 'delivery_local_preflight_failed'


def directory_target(target, *, root=None, originals=()):
    """Load only the explicitly configured local directory's current metadata."""
    if (not isinstance(target, dict) or set(target) != {'directory'}
            or not isinstance(target['directory'], str) or not target['directory'].strip()):
        raise ValueError('Delivery requires one explicit local target directory')
    directory = Path(target['directory'])
    observation = dict(resolved=directory.resolve(), is_directory=directory.is_dir())
    roots = set()
    if root is not None:
        # Protect both the configured path and the real ancestors of a
        # not-yet-created instance (e.g. /tmp points into /private on macOS).
        configured = Path(root).absolute()
        roots = {configured, configured.resolve()}
        originals = (*originals, *roots)
    # The isolated leaf runs without package imports. Compare the actual
    # directory identity across APFS case, Unicode and Data volume aliases.
    overlap = (any(path.is_relative_to(directory) for path in originals)
               or any(directory.is_relative_to(path) for path in roots))
    if roots and not overlap and observation['is_directory']:
        for path in roots:
            try:
                control = path.stat()
            except FileNotFoundError:
                continue
            if any(os.path.samestat(control, parent.stat()) for parent in directory.parents):
                overlap = True
                break
    if sys.platform == 'darwin' and originals and not overlap and observation['is_directory']:
        target_stat = directory.stat()
        # A firmlink can hide the Data mount itself from the lexical
        # ancestors of /Users or /private, even from a stat of "/".
        data = Path('/System/Volumes/Data')
        ancestors = {data, *data.parents}
        for path in originals:
            ancestors.update(path.parents)
            # For example /usr/local is shared but /usr itself has a
            # different inode on the two sides of the firmlink.
            prefix = Path(*path.parts[:len(data.parts)])
            alternate = (Path('/') / path.relative_to(prefix)
                         if str(prefix).casefold() == str(data).casefold()
                         else data / path.relative_to('/'))
            ancestors.update(alternate.parents)
            if path in roots:
                ancestors.update((path, alternate))
        for parent in ancestors:
            try:
                info = parent.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue  # The alternate hierarchy need not exist.
            if os.path.samestat(info, target_stat):
                overlap = True
                break
    return _validate_directory_target(directory, observation, overlap=overlap, root=root)


def _validate_directory_target(directory, observation, *, overlap, root):
    if (not directory.is_absolute() or observation['resolved'] != directory
            or not observation['is_directory'] or directory == Path('/')):
        raise ValueError('Delivery requires an existing explicit original target directory')
    if overlap:
        if root is not None:
            raise ValueError('Directory delivery target must not expose the control root')
        raise ValueError('Delivery target overlaps a selected original')
    return directory


def unstarted_result(request, note=PREFLIGHT_FAILED, *, diagnostic=None):
    """A failed local start says nothing about an earlier operation's effects."""
    return dict(operation_id=request['operation_id'], candidate_id=request['candidate_id'],
        artifact_ref=request['artifact_ref'],
        status='failed' if request['phase'] == 'promote' else 'unknown', note=note,
        **(dict(diagnostic=diagnostic) if diagnostic is not None else {}))


def descriptor(directory, *, python=sys.executable):
    directory = directory_target(dict(directory=str(Path(directory).absolute())))
    python = str(Path(python).absolute())
    if python == str(Path(sys.executable).absolute()):
        roots = [sys.base_prefix, sys.prefix]
    else:
        # A copied venv executable does not identify its base standard library.
        # Ask this exact interpreter during preparation, before freezing config.
        result = subprocess.run([python, '-I', '-c',
            'import json,sys;print(json.dumps([sys.base_prefix,sys.prefix]))'],
            check=True, capture_output=True, text=True, timeout=5)
        roots = json.loads(result.stdout)
    if (not isinstance(roots, list) or not roots or any(not isinstance(path, str)
            or not Path(path).is_absolute() or not Path(path).is_dir()
            or Path(path).resolve() in {Path('/'), Path.home().resolve()}
            or directory.is_relative_to(Path(path).resolve()) for path in roots)):
        raise ValueError('Delivery requires explicit Python runtime roots')
    module = str(Path(__file__).resolve())
    flags = ['-I', '-B', '-S'] if sys.platform == 'darwin' else []
    return dict(adapter=module, launcher_argv=[python, *flags, module, '--isolate'],
        config=dict(python=python, runtime_roots=list(dict.fromkeys(roots))),
        target=dict(directory=str(directory)), capabilities=[], readonly_inputs_version=1,
        effect_scope='Copy and confirm already retained declared files in a local directory only. '
                     'Does not train, run task-native submission or perform a scientific audit.',
        inputs=[dict(label='runtime-python', path=python)], source_roots=[str(directory)])


def _file_size(path):
    path = Path(path)
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise ValueError('Exact bounded delivery file required')
    return path.stat().st_size


def _guard(request, source=Path('/inputs/scid-current-protocol')):
    proof = next(item for item in request['inputs'] if item['label'] == 'scid-current-protocol')
    if _file_size(source) != proof['size_bytes']:
        raise ValueError('Frozen delivery protocol changed')
    runpy.run_path(str(source))['require_scope'](request['scope'])


def _input(name, paths):
    return paths[name] if paths is not None else Path('/inputs') / name


def _check_object_names(names):
    # Compare prefixes too. An aliased parent would leave an unconfirmable
    # directory even when its two children have distinct names.
    components = {}
    for name in names:
        path = Path(name)
        for component in (path, *path.parents):
            key = unicodedata.normalize('NFD', str(component)).casefold()
            if components.setdefault(key, component) != component:
                raise ValueError('Delivery object names overlap on macOS')
            if component != path and component.as_posix() in names:
                raise ValueError('Delivery file also names a directory')


def _manifest(request, paths=None):
    if (not re.fullmatch('[0-9a-f]{64}', request['operation_id'])
            or request['context'].get('kind') != 'managed_local_result'):
        raise ValueError('Exact managed local delivery required')
    objects = {name: digest for name, digest in request['object_refs'].items()
        if name == 'artifact' or name.startswith(('inputs/', 'outputs/'))}
    if sys.platform == 'darwin':
        _check_object_names(objects)
    if objects.get('artifact') != request['artifact_ref']:raise ValueError('Declared artifact identity changed')
    for name, digest in objects.items():
        if (Path(name).is_absolute() or '..' in Path(name).parts or '\\' in name
                or Path(name).as_posix() != name or _file_size(_input(name, paths)) != digest['size_bytes']):
            raise ValueError('Managed delivery object changed')
    return dict(version=1, operation_id=request['operation_id'], candidate_id=request['candidate_id'],
        artifact_ref=request['artifact_ref'], objects=objects, result=request['context'],
        qualification='Exact local directory delivery only; no scientific or external submission qualification.')


def _matches_original(source, delivered):
    with source.open('rb') as original, delivered.open('rb') as copy:
        while block := original.read(1024 * 1024):
            if copy.read(len(block)) != block:
                return False
        return not copy.read(1)


def _write(path, data):
    with path.open('xb') as stream:
        stream.write(data);stream.flush();os.fsync(stream.fileno())


def leaf(request, *, paths=None, target=None):
    if paths is None:
        _guard(request)
        target = Path('/target')
    manifest = _manifest(request, paths)
    destination = target / request['operation_id']
    reply = dict(operation_id=request['operation_id'], candidate_id=request['candidate_id'],
        artifact_ref=request['artifact_ref'])
    if request['phase'] == 'promote':
        if destination.exists() or destination.is_symlink():
            raise ValueError('Existing delivery requires confirmation, never another promotion')
        pending = target / ('.pending-' + request['operation_id'])
        pending.mkdir()  # An uncertain previous attempt must not be overwritten.
        for name in manifest['objects']:
            path = pending / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with _input(name, paths).open('rb') as source,path.open('xb') as sink:
                shutil.copyfileobj(source,sink,1024*1024);sink.flush();os.fsync(sink.fileno())
            if _file_size(path) != manifest['objects'][name]['size_bytes']:raise ValueError('Delivered object changed')
        with (pending/'manifest.json').open('x',encoding='utf-8') as stream:
            json.dump(manifest,stream,sort_keys=True,allow_nan=False);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.rename(pending, destination)
        descriptor = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)
    elif request['phase'] != 'confirm':
        raise ValueError('Directory adapter provides promotion and confirmation only')
    try:
        original = destination / 'manifest.json'
        if original.resolve()!=original:raise ValueError('Exact bounded delivery manifest required')
        # Case-insensitive volumes can also be mounted inside Linux guests.
        with os.scandir(target) as entries:
            if not any(item.name == request['operation_id'] for item in entries):
                destination.lstat()
                raise ValueError('Delivered operation spelling changed')
        children = {}
        for name in ('manifest.json', *manifest['objects']):
            parent = destination
            for part in Path(name).parts:
                if parent not in children:
                    if parent.is_symlink():
                        raise ValueError('Delivered directory is a symbolic link')
                    children[parent] = set(os.listdir(parent))
                if part not in children[parent]:
                    (parent / part).lstat()  # Preserve the actual failure for missing entries.
                    raise ValueError('Delivered path spelling differs from the original')
                parent = parent / part
        actual = json.loads(original.read_text())
        if actual != manifest:
            diagnostic = 'Delivered manifest differs from the exact original operation manifest'
        elif not all(_file_size(destination / name) == digest['size_bytes'] for name, digest in manifest['objects'].items()):
            diagnostic = 'A delivered object size differs from the exact original manifest'
        elif request['phase'] == 'confirm' and not all(
                _matches_original(_input(name, paths), destination / name) for name in manifest['objects']):
            diagnostic = 'Delivered content differs from the exact original object'
        else:
            return dict(reply, status='confirmed', note='exact_local_directory_delivery_confirmed')
    except (OSError, ValueError) as error:
        diagnostic = type(error).__name__ + ': ' + str(error)
    return dict(reply, status='unknown', note='exact_local_directory_delivery_not_confirmed', diagnostic=diagnostic)


def _darwin_profile(read_files, target, *, promote):
    """Keep paths out of Seatbelt source and allow stat only on necessary ancestors."""
    files = set(read_files)
    parents = {parent for path in files | {target} for parent in path.parents}
    names = {path: f'P{i}' for i, path in enumerate(sorted(files | parents | {target}))}
    directory = f'(subpath (param "{names[target]}"))'
    rules = ['(version 1)', '(deny default)', f'(allow file-read* {directory})']
    for operation, paths in [('file-read-metadata', parents), ('file-read*', files)]:
        rules.extend(f'(allow {operation} (literal (param "{names[path]}")))' for path in sorted(paths))
    if promote:
        rules.append(f'(allow file-write* {directory})')
    return '\n'.join(rules).encode(), [value for path, key in names.items()
                                       for value in (key.encode(), os.fsencode(path))]


def _restrict_darwin(read_files, target, *, promote):
    """Enter Seatbelt once, inside the dedicated, already loaded Python leaf."""
    import ctypes
    profile, values = _darwin_profile(read_files, target, promote=promote)
    params = (ctypes.c_char_p * (len(values) + 1))(*values, None)
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    init = lib.sandbox_init_with_parameters
    init.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p),
                     ctypes.POINTER(ctypes.c_char_p)]
    error = ctypes.c_char_p()
    if init(profile, 0, params, ctypes.byref(error)):
        raise OSError(ctypes.get_errno(), (error.value or b'Seatbelt unavailable').decode(errors='replace'))


def _darwin_leaf(request):
    # runpy imports pkgutil lazily. Load this stdlib dependency before locking
    # down module lookup, keeping all protocol reads and execution inside.
    import pkgutil  # noqa: F401
    proof = next(row for row in request['inputs'] if row['label'] == 'scid-current-protocol')
    protocol = Path(proof['path'])
    if protocol != Path(__file__).resolve().with_name('protocol.py'):
        raise ValueError('Unexpected delivery protocol')
    paths = {name: Path(row['path']) for name, row in request['object_refs'].items()}
    target = directory_target(request['target'], originals=(*paths.values(), protocol))
    # Seatbelt setup still precedes any effect, even after execve. Once the
    # protocol runs, a permission error can follow a write to the target.
    try:
        _restrict_darwin([*paths.values(), protocol], target, promote=request['phase'] == 'promote')
    except OSError:
        traceback.print_exc(file=sys.stderr)
        return unstarted_result(request)
    _guard(request, protocol)
    return leaf(request, paths=paths, target=target)


def _probe_darwin():
    module = Path(__file__).resolve()
    outside = Path(sys.executable).resolve(strict=True)
    _restrict_darwin([], module.parent, promote=False)
    with module.open('rb') as stream:
        stream.read(1)
    for name, check in [('outside metadata', outside.stat),
                        ('outside read', lambda: os.close(os.open(outside, os.O_RDONLY))),
                        ('read-only target write', lambda: os.close(os.open(module, os.O_WRONLY)))]:
        try:
            check()
        except PermissionError:
            continue
        raise RuntimeError(f'Seatbelt probe unexpectedly allowed {name}')


def isolate(request, adapter):
    stage = Path(request['stage'])
    if stage.resolve() != stage or not stage.is_dir() or request['phase'] not in {'promote', 'confirm'}:
        raise ValueError('Exact isolated directory delivery stage required')
    if set(request['config']) != {'python', 'runtime_roots'}:
        raise ValueError('Explicit directory target and runtime required')
    target = directory_target(request['target'])
    python = Path(request['config']['python'])
    proof = next(item for item in request['inputs'] if item['label'] == 'runtime-python')
    if str(python.absolute()) != proof['invoked_path'] or str(python.resolve()) != proof['path']:
        raise ValueError('Frozen delivery runtime changed')
    roots = request['config']['runtime_roots']
    if not isinstance(roots, list) or not roots:
        raise ValueError('Delivery requires explicit Python runtime roots')
    for path in roots:
        if (not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_dir()
                or Path(path).resolve() in {Path('/'), Path.home().resolve()}
                or stage.is_relative_to(Path(path).resolve()) or target.is_relative_to(Path(path).resolve())):
            raise ValueError('Python runtime overlaps private delivery paths')
    objects=request.get('object_refs')
    if not isinstance(objects,dict):raise ValueError('Selected delivery originals are unavailable')
    labels=[]
    for label,reference in objects.items():
        name=Path(label) if isinstance(label,str) else Path('/')
        if (not name.parts or name.is_absolute() or '..' in name.parts or '\\' in label
                or name.as_posix()!=label or any(name.is_relative_to(old) or old.is_relative_to(name) for old in labels)
                or not isinstance(reference,dict) or set(reference)!={'path','size_bytes'}
                or type(reference['size_bytes']) is not int or reference['size_bytes']<0):
            raise ValueError('Selected delivery original binding changed')
        original=Path(reference['path'])
        mountpoint=stage/'inputs'/name
        if (not original.is_absolute() or _file_size(original)!=reference['size_bytes']
                or _file_size(mountpoint)!=0):
            raise ValueError('Selected delivery original or mountpoint changed')
        labels.append(name)
    if sys.platform == 'darwin':
        os.chdir('/')
        return os.execve(str(python), [str(python), '-I', '-B', '-S', adapter, '--darwin-leaf'],
                         {'PATH': os.defpath})
    bwrap = shutil.which('bwrap')
    if bwrap is None:raise ValueError('Directory delivery requires the qualified namespace launcher')
    args = [bwrap, '--unshare-user', '--unshare-pid', '--unshare-net', '--unshare-ipc', '--unshare-uts',
        '--die-with-parent', '--new-session', '--clearenv', '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    for path in dict.fromkeys(['/usr', '/bin', '/lib', '/lib64', *roots]):
        if Path(path).exists():args += ['--ro-bind', path, path]
    for path in dict.fromkeys([str(python), str(python.resolve())]):
        if not any(Path(path).is_relative_to(root) for root in ['/usr', '/bin', '/lib', '/lib64', *roots]):
            args += ['--ro-bind', path, path]
    args += ['--ro-bind',str(stage/'inputs'),'/inputs','--ro-bind',adapter,'/delivery.py',
        '--bind' if request['phase']=='promote' else '--ro-bind',str(target),'/target']
    for name in labels:
        original = objects[str(name)]['path']
        args += ['--ro-bind',str(original),str(Path('/inputs')/name)]
    args += ['--setenv','PATH',os.defpath,'--chdir','/tmp','--',str(python),'-I','/delivery.py','--leaf']
    os.execv(bwrap, args)


def isolated_entry(request, adapter):
    """Report pre-exec failures here. The Darwin leaf owns Seatbelt setup.

    A failed namespace or missing leaf reply remains uncertain. Host details
    stay in stderr; the delivery owner cleans that retained stream and binds
    its diagnostic to this operation's leaf record.
    """
    try:
        with tempfile.TemporaryFile(mode='w+',encoding='utf-8') as stream:
            json.dump(request,stream,allow_nan=False);stream.flush();stream.seek(0);os.dup2(stream.fileno(),0)
            isolate(request, adapter)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        print(json.dumps(unstarted_result(request), allow_nan=False))


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe'] and sys.platform == 'darwin':
        _probe_darwin()
        sys.exit(0)
    request=json.load(sys.stdin)
    if sys.argv[1] == '--isolate':
        isolated_entry(request, str(Path(sys.argv[2]).resolve()))
    elif sys.argv[1:] == ['--darwin-leaf'] and sys.platform == 'darwin':
        print(json.dumps(_darwin_leaf(request), allow_nan=False))
    elif sys.argv[1:] == ['--leaf'] and sys.platform != 'darwin':
        print(json.dumps(leaf(request), allow_nan=False))
    else:
        raise ValueError('Directory delivery requires its isolated entry')
