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
