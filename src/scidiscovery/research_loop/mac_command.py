"""Compile an explicit workspace plan for a non-app-server command on macOS."""
from pathlib import Path
import shutil
import sys

from . import mac_input_view, shared_input_views as views
from .experiments import UnsupportedExecution


_BASE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-exec process-fork sysctl-read file-map-executable)
(allow signal (target self))
(allow file-read* (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/usr/bin") (subpath "/bin") (subpath "/usr/sbin") (subpath "/sbin")
    (literal "/private/etc/localtime") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-write* (literal "/dev/null") (literal "/dev/zero"))
(allow mach-lookup (global-name "com.apple.system.logger")
    (global-name "com.apple.system.notification_center") (global-name "com.apple.system.opendirectoryd.libinfo"))
"""


def command_prefix(*, read, write, protected, output=None, hidden=()):
    """Pass paths as parameters, never as Seatbelt language fragments."""
    writable = set(write)
    files = {output} if output else set()
    paths = set(read) | writable | set(protected) | files | set(hidden)
    if any(not path.is_absolute() or path == Path('/') or '..' in path.parts for path in paths):
        raise UnsupportedExecution('Expected absolute bounded command grants')
    parents = {parent for path in paths for parent in path.parents}
    names = {path: f'P{i}' for i, path in enumerate(sorted(paths | parents))}
    rules = [_BASE]

    def add(operation, values, kind='subpath'):
        if values:
            filters = ' '.join(f'({kind} (param "{names[p]}"))' for p in sorted(values))
            rules.append(f'({operation} {filters})')

    add('allow file-read-metadata', parents, 'literal')
    add('allow file-read*', read)
    add('allow file-read* file-write*', writable)
    add('allow file-read* file-write*', files, 'literal')
    add('deny file-write-unlink', writable, 'literal')
    add('deny file-write*', protected)
    add('deny file-read* file-write*', hidden)
    return ['/usr/bin/sandbox-exec', *(f'-D{name}={path}' for path, name in names.items()),
            '-p', '\n'.join(rules)]


def sandbox_command(prefix, args):
    """Execute CPython directly while retaining its macOS virtual environment."""
    if args[0] == sys.executable:
        binary = str(Path(sys.executable).resolve(strict=True))
        if binary != sys.executable:
            # Seatbelt grants the resolved runtime, not intermediate symlinks.
            # CPython uses the launcher path to find the original pyvenv.cfg.
            return [*prefix, '/usr/bin/env', f'__PYVENV_LAUNCHER__={sys.executable}',
                    binary, *args[1:]]
    return [*prefix, *args]


def launch_facts(backend, sources, args, *, code_mounts, context):
    """Custom external commands receive one result file and no host login directory."""
    options = backend.options or {}
    job, work = sources['job'], sources['work']
    if (backend.standard or job['experiment_mode'] != 'external' or options.get('network') is not False
            or (job.get('skill_binding') or {}).get('items') or args[:len(backend.launcher)] != backend.launcher):
        raise UnsupportedExecution('Custom commands require offline external mode and explicit workspace permissions')
    record = sources['native']['record']
    output = views._exact(record / 'result.pending.json')
    start = len(backend.launcher)
    if args[start:start+4] != ['exec', '--json', '--output-last-message', str(output)]:
        raise UnsupportedExecution('Custom command result must belong to this attempt')
    program = shutil.which(backend.launcher[0])
    if not program:
        raise UnsupportedExecution('Custom command unavailable')
    runtime = {Path(program).resolve(strict=True)}
    runtime.update(Path(arg).resolve() for arg in backend.launcher[1:] if Path(arg).is_absolute() and Path(arg).is_file())
    if Path(sys.executable).resolve() in runtime:
        runtime.update((Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(__file__).resolve().parents[1]))
    if any(path in (Path('/'), Path.home()) or sources['root'].is_relative_to(path)
           or path.is_relative_to(sources['root']) for path in runtime):
        raise UnsupportedExecution('Command runtime overlaps the private instance')
    with mac_input_view.task_view(sources, code_mounts=code_mounts, options=options, context=context) as (plan, targets):
        hidden = [work / name for name in ('.git', '.agents', '.codex', '.pi', '.aws')]
        if sources['author'] is not None:
            hidden.append(work / 'science-task.json')
        prefix = command_prefix(read={work, *runtime, *targets}, write=plan.write_slots,
                                protected=(*plan.protected, *plan.live_readonly), output=output, hidden=hidden)
        return dict(enforcement='mac_command', prefix=prefix, release_view=mac_input_view.retire)


def local_python(config, accepted, command, cwd):
    """Run an accepted Python export in a private view of the logical node."""
    import tempfile
    from . import code_versions, contracts, experiments, local_experiments, worker_execution_bridge

    if (config.get('run_argv') != [sys.executable] or command != accepted['command']
            or command[:1] != config['run_argv'] or accepted['script_index'] != 1
            or accepted.get('base_identity') is not None or 'code_version' not in accepted
            or accepted.get('snapshot_files') or cwd != accepted.get('cwd')):
        raise UnsupportedExecution('Local macOS execution requires frozen code and the host Python interpreter')
    frozen = dict(config, execution_interface=accepted['interface'])
    root = experiments._code_version_binding(frozen, accepted)
    step = config['scope']['step']
    work = views._exact(contracts.workspace(root, step))
    runtime = views._exact(Path(cwd) if cwd else work)
    if runtime != work and (not runtime.is_relative_to(work / 'experiments')
            or runtime == work / 'experiments' or cwd != accepted.get('experiment_directory')):
        raise UnsupportedExecution('Expected a task-bound experiments directory')
    version = accepted['code_version']
    if command[1] != accepted['source_script']:
        raise ValueError('Experiment script differs from the accepted code')
    inputs = mac_input_view.registered_sources(root, work)
    export = code_versions.materialize(root, step=step, call_id=accepted['call_id'],
                                       code_version=version, context=worker_execution_bridge.operation_context())
    output = (local_experiments.artifact_directory(frozen, accepted['call_id'])
              if runtime != work else work / 'artifacts')
    views._exact(output)
    if not output.is_dir() or any(p.is_relative_to(output) or output.is_relative_to(p) for p in inputs):
        raise UnsupportedExecution('Experiment artifacts must be separate from the inputs')
    libraries = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
    if any(p in (Path('/'), Path.home()) or root.is_relative_to(p) or p.is_relative_to(root) for p in libraries):
        raise UnsupportedExecution('Python runtime overlaps private controls')
    # Keep the Agent's draft and all host evidence at their original paths.
    # Only this call sees the frozen export as code/ and its own artifacts/.
    view = Path(tempfile.mkdtemp(prefix='scid-local-')).resolve()
    try:
        run = view / runtime.relative_to(work)
        run.mkdir(parents=True, exist_ok=True)
        code = view / version['logical_root']
        code.parent.mkdir(parents=True, exist_ok=True)
        code.symlink_to(export)
        (view / 'inputs').symlink_to(work / 'inputs')
        (run / 'artifacts').symlink_to(output)
        scratch = view / 'tmp'
        scratch.mkdir()
        prefix = command_prefix(read={view, export, work / 'inputs', *inputs, *libraries},
                                write={output, scratch}, protected=())
        python = [sys.executable, '-B', '-E', '-s', str(code / version['entry']), *command[2:]]
        argv = ['/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', f'HOME={scratch}', f'TMPDIR={scratch}',
                'LANG=en_US.UTF-8', *sandbox_command(prefix, python)]
    except BaseException:
        shutil.rmtree(view)
        raise

    def finish(returncode, cleanup, complete):
        if cleanup:
            shutil.rmtree(view)
    return argv, str(run), finish
