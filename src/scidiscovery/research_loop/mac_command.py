"""Compile an explicit workspace plan for a non-app-server command on macOS."""
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys

from . import mac_input_view, shared_input_views as views
from .experiments import UnsupportedExecution


_BASE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-exec process-fork sysctl-read file-map-executable)
(allow signal (target same-sandbox))
(allow file-read* (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/usr/bin") (subpath "/bin") (subpath "/usr/sbin") (subpath "/sbin")
    (literal "/private/etc/localtime") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-write* (literal "/dev/null") (literal "/dev/zero"))
(allow mach-lookup (global-name "com.apple.system.logger")
    (global-name "com.apple.system.notification_center") (global-name "com.apple.system.opendirectoryd.libinfo"))
"""


_NETWORK = """(allow network-outbound (remote tcp) (remote udp) (literal "/private/var/run/mDNSResponder"))
(allow file-read* (literal "/private/etc/hosts") (literal "/private/etc/resolv.conf")
    (literal "/private/var/run/resolv.conf") (literal "/private/var/run/mDNSResponder")
    (literal "/private/etc/services") (subpath "/private/etc/ssl"))
"""


def command_prefix(*, read, write, protected, read_files=(), output=None, hidden=(), network=False,
                   experiment=False, ipc_directory=None, shm_name=None):
    """Pass paths as parameters, never as Seatbelt language fragments."""
    writable = set(write)
    if ipc_directory is not None and (not experiment or ipc_directory not in writable):
        raise UnsupportedExecution('Local IPC requires a writable experiment directory')
    if shm_name is not None and ipc_directory is None:
        raise UnsupportedExecution('Named shared memory requires Local IPC')
    files = {output} if output else set()
    paths = set(read) | set(read_files) | writable | set(protected) | files | set(hidden)
    if any(not path.is_absolute() or path == Path('/') or '..' in path.parts for path in paths):
        raise UnsupportedExecution('Expected absolute bounded command grants')
    parents = {parent for path in paths for parent in path.parents}
    names = {path: f'P{i}' for i, path in enumerate(sorted(paths | parents))}
    rules = [_BASE]
    parameters = [f'-D{name}={path}' for path, name in names.items()]
    if ipc_directory is not None:
        # Only filesystem-addressed Unix sockets in this call's private TMPDIR.
        rules.append(f'(allow network* (subpath (param "{names[ipc_directory]}")))')
        if shm_name is not None:
            # multiprocessing.shared_memory prepends the slash on POSIX.
            parameters.append(f'-DSHM=/{shm_name}')
            rules.append('(allow ipc-posix-shm* (ipc-posix-name (param "SHM")))')
    if network:
        rules.append(_NETWORK)

    def add(operation, values, kind='subpath'):
        if values:
            filters = ' '.join(f'({kind} (param "{names[p]}"))' for p in sorted(values))
            rules.append(f'({operation} {filters})')

    add('allow file-read-metadata', parents, 'literal')
    add('allow file-read*', read)
    add('allow file-read*', read_files, 'literal')
    add('allow file-read* file-write*', writable)
    add('allow file-read* file-write*', files, 'literal')
    add('deny file-write-unlink', writable, 'literal')
    add('deny file-write*', protected)
    add('deny file-read* file-write*', hidden)
    return ['/usr/bin/sandbox-exec', *parameters, '-p', '\n'.join(rules)]


def _launcher_files(launcher):
    """Follow venv and Homebrew directory links without granting their subtrees."""
    links = {}
    def follow(path):
        current = Path(path.anchor)
        for part in path.parts[1:]:
            if part == '..':
                current = current.parent
                continue
            current /= part
            if current in links:
                if links[current] is None:
                    raise UnsupportedExecution('Python launcher symlink loop')
                current = links[current]
            elif current.is_symlink():
                links[current] = None
                links[current] = follow(current.parent / current.readlink())
                current = links[current]
        return current

    executable = follow(launcher)
    return executable, {launcher, executable, *links}


def python_environment(roots=None):
    """Read the selected environment and its Python installation, including uv links."""
    if roots is None:
        roots = (sys.prefix, sys.base_prefix)
    paths = {Path(root).resolve() for root in roots}
    return {p.parent if p.parent.name == 'python' and p.name.startswith('cpython-') else p
            for p in paths}


def _owns_result(args, work, workspace, output):
    """Match the output slot of Codex.launch or Codex.resume, excluding the launcher."""
    if args[:1] != ['exec'] or sum(arg == '--output-last-message' or
            arg.startswith(('--output-last-message=', '-o')) for arg in args) != 1:
        return False
    result = ['--output-last-message', str(output)]
    if args[1:5] == ['-C', str(work), '--sandbox', workspace]:
        # Resume moves all config pairs and global flags ahead of the subcommand.
        i = 5
        while i + 1 < len(args) and args[i] == '-c' and '=' in args[i+1]:
            i += 2
        for flag in ('--skip-git-repo-check', '--ignore-user-config'):
            if args[i:i+1] == [flag]:
                i += 1
        return (len(args) == i + 8 and args[i:i+3] == ['resume', '--json', '--model']
                and args[i+4:i+6] == result and args[-1] == '-')
    # Managed Local inserts the child PATH before the ordinary exec flags.
    managed = len(args) > 2 and args[1] == '-c' and args[2].startswith('shell_environment_policy.set.PATH=')
    i = 3 if managed else 1
    return args[i:i+3] == ['--json', *result]


def launch_facts(backend, sources, args, *, code_mounts, context):
    """Custom external commands receive one result file and no host login directory."""
    from .backends import _native_options
    options = _native_options(backend.options)
    if backend.standard:
        raise UnsupportedExecution('Custom commands cannot attest native tools or skills')
    record = sources['native']['record']
    output = views._exact(record / 'result.pending.json')
    start = len(backend.launcher)
    if not _owns_result(args[start:], sources['work'], options['workspace'], output):
        raise UnsupportedExecution('Custom command result must belong to this attempt')
    return command_facts(backend.launcher, options, sources, args, output=output,
                         code_mounts=code_mounts, context=context)


def command_facts(launcher, options, sources, args, *, output, code_mounts, context):
    """Compile workspace grants. Stdio protocols get no private output file."""
    job, work = sources['job'], sources['work']
    if (options['web'] != 'disabled' or options['subagents'] or (job.get('skill_binding') or {}).get('items')
            or args[:len(launcher)] != launcher):
        raise UnsupportedExecution('Custom commands cannot attest native tools or skills')
    program = shutil.which(launcher[0])
    if not program:
        raise UnsupportedExecution('Custom command unavailable')
    runtime = {Path(program).resolve(strict=True)}
    runtime.update(Path(arg).resolve() for arg in launcher[1:] if Path(arg).is_absolute() and Path(arg).is_file())
    if Path(sys.executable).resolve() in runtime or sources['native'].get('experiment_launcher') is not None:
        # Python enumerates the import root before opening its package.
        runtime.update(views.experiment_import_roots())
        runtime.update(python_environment())
    if any(path in (Path('/'), Path.home()) or sources['root'].is_relative_to(path)
           or path.is_relative_to(sources['root']) for path in runtime):
        raise UnsupportedExecution('Command runtime overlaps the private instance')
    with mac_input_view.task_view(sources, code_mounts=code_mounts, options=options,
                                  runtime_targets=runtime, context=context) as (plan, targets):
        hidden = [work / name for name in ('.git', '.agents', '.codex', '.pi', '.aws')]
        if sources['author'] is not None:
            hidden.append(work / 'science-task.json')
        prefix = command_prefix(read={work, *runtime, *targets}, write=plan.write_slots,
                                protected=(*plan.protected, *plan.live_readonly), output=output, hidden=hidden,
                                network=options['network'])
        return dict(enforcement='mac_command', prefix=prefix, release_view=mac_input_view.retire)


def _snapshot_files(config, runtime, run, files, *, facts):
    """Expose only accepted task materials at their original relative names."""
    from . import experiment_client, experiments
    sources = set()
    for item in files:
        name = Path(item['name'])
        if name.is_absolute() or '..' in name.parts or not name.parts or name.parts[0] == 'artifacts':
            raise experiments.IntegrityError('Invalid experiment material path')
        current = experiment_client._observe_input_reference(config, runtime / name, facts=facts)
        if any(current[key] != item.get(key) for key in ('path', 'size_bytes', 'file_stat')):
            raise experiments.IntegrityError('Scientific input differs from its accepted original')
        source = views._exact(item['path'])
        target = run / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
        sources.add(source)
    return sources


def _retained_script(config, accepted, work, command, cwd):
    """Legacy commands execute from the call snapshot verified by LocalExecution."""
    from . import experiments
    directory = experiments.Records(config).directory(accepted['call_id'])
    if 'entry' in accepted:
        run = views._exact(directory / 'inputs')
        script = views._exact(run / accepted['entry'])
        if not script.is_relative_to(run) or cwd != str(run):
            raise experiments.IntegrityError('Experiment snapshot escaped its retained directory')
        read = {run}
    else:
        run = work
        script = views._exact(directory / 'source.py')
        if cwd not in (None, str(work)):
            raise UnsupportedExecution('Standalone script requires the task workspace')
        read = {script}
    if command[accepted['script_index']] != str(script):
        raise experiments.IntegrityError('Experiment script differs from the retained snapshot')
    return run, script, read, views._exact(run / 'artifacts')


def bind_local_python(record, work, attempt):
    """Acquire one attempt's launch policy in the fresh bridge interpreter."""
    from functools import partial
    from . import contracts, experiments
    path = record / 'native-execution-permissions.json'
    if not os.path.lexists(path):
        # Standalone receivers without a native grant have no outbound
        # network or alternate interpreter authority.
        return partial(local_python, managed=True)
    permissions = contracts.read(contracts.regular(path))
    if (permissions.get('executor') != 'local_execution:command'
            or permissions.get('native_attempt') != attempt or permissions.get('workspace') != str(work)
            or type(permissions.get('experiment_network', False)) is not bool
            or type(permissions.get('experiment_tmpdir_write', True)) is not bool
            or type(permissions.get('experiment_local_ipc', False)) is not bool
            or type(permissions.get('experiment_named_shm', False)) is not bool
            or (permissions.get('experiment_local_ipc') and not permissions.get('experiment_tmpdir_write', True))
            or (permissions.get('experiment_named_shm') and not permissions.get('experiment_local_ipc'))):
        raise experiments.IntegrityError('Local permissions differ from the original native attempt')
    return partial(local_python, managed=True, permissions=permissions)


SHM_PENDING = '.mac-shm-pending'


def _shm_binding(directory, name):
    return hashlib.sha256(os.fsencode(directory) + b'\0' + name.encode('ascii')).hexdigest()


def _retire_shm(directory, name, *, unlink):
    if unlink:
        import _posixshmem
        with suppress(FileNotFoundError):
            _posixshmem.shm_unlink('/' + name)
    (directory / SHM_PENDING).unlink()


def discard_unreleased_marker(directory, accepted):
    """Under the original writer lease, retire only a legacy pre-launch marker."""
    from . import experiments
    pending = directory / SHM_PENDING
    if not os.path.lexists(pending):
        return  # Another writer retired it before we acquired the lease.
    # Older launchers created empty log sinks before the marker. They could
    # not release stdin before durable process publication. Recheck under
    # the lease, distinguishing missing receipts from unreadable ones.
    for name in ('process.json', 'terminal.json', 'completed.json', 'execution-observation.json'):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        raise experiments.IntegrityError('Local launch evidence conflicts with an unreleased marker')
    # Local lookup can publish the original handle even while startup is
    # unknown. Preserve it, and reject a handle for any other call.
    if (os.path.lexists(directory / 'submission.json')
            and experiments.external_for_accepted(directory, accepted) != directory.name):
        raise experiments.IntegrityError('Local lookup belongs to another call')
    for stream in ('stdout.raw', 'stderr.raw'):
        path = directory / stream
        experiments.read(path, limit=0)
        if not path.stat().st_mode & 0o200:
            raise experiments.IntegrityError('Local output already sealed')
    if not re.fullmatch(rb'scid-[0-9a-f]{24}', experiments.read(pending, limit=29)):
        raise experiments.IntegrityError('Invalid unreleased shared memory marker')
    # No process binding exists. Never use this name to unlink an OS object.
    pending.unlink()


def recover_shm(directory, identity):
    """Called only after the original group stopped, under its writer lease."""
    from . import experiments, host_clock, runtime
    pending = directory / SHM_PENDING
    if not os.path.lexists(pending):
        return
    raw = experiments.read(pending, limit=29)
    if (not re.fullmatch(rb'scid-[0-9a-f]{24}', raw)
            or identity.get('mac_shm_binding') != _shm_binding(directory, raw.decode('ascii'))):
        raise experiments.IntegrityError('Pending shared memory differs from the original Local process')
    # A reboot already destroyed the object. Never touch a new boot's namespace.
    current = host_clock.boot_id()
    if (not isinstance(identity.get('boot_id'), str) or not identity['boot_id']
            or type(identity.get('pgid')) is not int or identity.get('pid') != identity['pgid']
            or identity.get('sid') != identity['pid'] or not runtime._group_boot_valid(identity, current)):
        raise experiments.IntegrityError('Pending shared memory has no valid original boot or session')
    _retire_shm(directory, raw.decode('ascii'), unlink=identity['boot_id'] == current)


def local_python(config, accepted, command, cwd, *, permissions=None, managed=False):
    """Run only an accepted Python invocation with its own isolated input view."""
    import tempfile
    from . import (code_versions, contracts, experiment_client, experiments, local_experiments,
                   python_environment as python, worker_execution_bridge)

    argv = config['run_argv']
    if (not python.is_python_command(argv) or command != accepted['command']
            or command[:len(argv)] != argv or accepted['script_index'] != len(argv)
            or cwd != accepted.get('cwd')):
        raise UnsupportedExecution('Expected the frozen macOS Python command and working directory')
    frozen = dict(config, execution_interface=accepted['interface'])
    version = accepted.get('code_version')
    root, job = (experiments._code_version_facts(frozen, accepted) if version
                 else experiment_client.configuration_task(frozen))
    step = config['scope']['step']
    work = views._exact(contracts.workspace(root, step))
    if permissions is not None and (accepted.get('native_attempt') != permissions['native_attempt']
                                    or permissions['workspace'] != str(work)):
        raise experiments.IntegrityError('Local command differs from the original native attempt')
    bindings = mac_input_view.registered_sources(root, work)
    inputs = set(bindings.values())
    grants = permissions or {}
    runtime = grants.get('experiment_python')
    if runtime is not None:
        if runtime['run_argv'] != argv:
            raise experiments.IntegrityError('Experiment Python differs from its frozen attempt')
        libraries = python_environment([views._exact(path) for path in runtime['runtime_roots']])
    elif argv[0] == sys.executable:
        libraries = python_environment()
    else:
        raise experiments.IntegrityError('Experiment Python differs from its frozen attempt')
    # A launcher may live outside both prefixes. Preserve the venv spelling
    # for exec and grant only the selected file and its target, never their bin dirs.
    launcher = Path(argv[0])
    executable, programs = _launcher_files(launcher)
    capture = grants.get('experiment_runtime')
    if capture is not None:
        if str(executable) != capture['launcher_target']:
            raise experiments.IntegrityError('Python launcher target differs from its frozen attempt')
        for name in capture['runtime_files']:
            library = views._exact(name)
            if not python.is_cellar_library(library) or not library.is_file():
                raise UnsupportedExecution('Selected Python library is unavailable')
            programs.add(library)
        for name, target in capture.get('runtime_aliases', {}).items():
            alias, library = Path(name), Path(target)
            if target not in capture['runtime_files']:
                raise experiments.IntegrityError('Python library alias has no frozen target')
            formula_version, opt, directory = python.cellar_paths(library)
            if (alias.parent not in (library.parent, directory) or alias.suffix != '.dylib'
                    or alias.resolve() != library):
                raise experiments.IntegrityError('Python library alias differs from its frozen attempt')
            if alias.parent == directory:
                if not opt.is_symlink() or opt.resolve() != formula_version:
                    raise experiments.IntegrityError('Python formula link differs from its frozen attempt')
                programs.add(opt)
            programs.add(alias)
    if any(p in (Path('/'), Path.home()) or root.is_relative_to(p) or p.is_relative_to(root)
           for p in libraries | programs):
        raise UnsupportedExecution('Python runtime overlaps private controls')
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise UnsupportedExecution('Selected Python interpreter is not executable')
    # Darwin's sun_path is 104 bytes. Leave room for multiprocessing's
    # pymp-XXXXXXXX/listener-XXXXXXXX below the private scratch directory.
    ipc = grants.get('experiment_local_ipc') is True
    shm_name = None
    if grants.get('experiment_named_shm') is True:
        import secrets
        # One exact name per launch. Stay below Darwin's 31-byte limit,
        # including the leading slash. Never use a caller-supplied name.
        shm_name = 'scid-' + secrets.token_hex(12)
    view = Path(tempfile.mkdtemp(prefix='scid-local-', dir='/tmp' if ipc else None)).resolve()
    try:
        scratch = view / 'tmp'
        scratch.mkdir(mode=0o700)
        writable = {scratch} if grants.get('experiment_tmpdir_write', True) else set()
        project = None
        if version:
            project = job.get('project')
            runtime = views._exact(Path(cwd) if cwd else work)
            if project:
                if runtime != Path(project['base_root']) or accepted.get('snapshot_files'):
                    raise UnsupportedExecution('Project command requires the frozen base directory')
            elif runtime != work and (not runtime.is_relative_to(work / 'experiments')
                    or runtime == work / 'experiments' or cwd != accepted.get('experiment_directory')):
                raise UnsupportedExecution('Expected a task-bound experiments directory')
            source = work / version['logical_root'] / version['entry']
            if command[len(argv)] != str(source) or accepted['source_script'] != str(source):
                raise experiments.IntegrityError('Experiment script differs from the accepted code')
            export = code_versions.materialize(root, step=step, call_id=accepted['call_id'],
                code_version=version, context=worker_execution_bridge.operation_context())
            output = (local_experiments.artifact_directory_from_facts(frozen, accepted['call_id'],
                      root=root, work=work, job=job)
                      if runtime != work else work / 'artifacts')
            (view / 'inputs').symlink_to(work / 'inputs')
            if project:
                from . import mac_project
                run = view / 'project'
                project_scratch = view / 'project-scratch'
                read = mac_project.experiment(project, run, export, output, project_scratch,
                                              worker_execution_bridge.operation_context())
                writable.update(project_scratch / name for name in project['scratch'])
                script = run / version['entry']
            else:
                run = view / runtime.relative_to(work)
                run.mkdir(parents=True, exist_ok=True)
                code = view / version['logical_root']
                code.parent.mkdir(parents=True, exist_ok=True)
                code.symlink_to(export)
                script = code / version['entry']
                read = {export}
                if files := accepted.get('snapshot_files'):
                    if runtime == work:
                        raise experiments.IntegrityError('Scientific code snapshots require their accepted experiment directory')
                    facts = experiment_client.expand_client_facts(root, work, job)
                    read.update(_snapshot_files(frozen, runtime, run, files, facts=facts))
                # Never grant writes over a projected material or its parents.
                # An existing work slot here can only come from a snapshot.
                if runtime != work and not os.path.lexists(run / 'work'):
                    (run / 'work').mkdir(mode=0o700)
                    writable.add(run / 'work')
                (run / 'artifacts').symlink_to(output)
        else:
            run, script, read, output = _retained_script(frozen, accepted, work, command, cwd)
            # Direct registered inputs have no per-call source.py. Run their checked logical
            # name without exposing the host record path in argv.
            if 'entry' not in accepted and 'script' in accepted and accepted['script']['path'] != str(script):
                logical = Path(accepted['source_script'])
                original = bindings.get(logical)
                if (not (logical.is_relative_to(work / 'inputs') or views.wake_output(work, logical))
                        or original is None
                        or experiments.proof(original) != accepted['script']):
                    raise experiments.IntegrityError('Input script differs from its accepted original')
                script = logical
                read = {script}
            if run == work:
                # Darwin getcwd() needs a readable directory for multiprocessing
                # spawn. Keep the task root private, as for versioned commands.
                run = view / 'work'
                run.mkdir()
                (run / 'inputs').symlink_to(work / 'inputs')
                (run / 'artifacts').symlink_to(output)
        views._exact(output)
        if not output.is_dir() or any(p.is_relative_to(output) or output.is_relative_to(p) for p in inputs):
            raise UnsupportedExecution('Experiment artifacts must be separate from the inputs')
        outputs = ({output / 'project' / name for name in project['outputs']} if project else {output})
        prefix = command_prefix(read={view, *read, work / 'inputs', *inputs, *libraries},
                                read_files=programs, write=outputs | writable, experiment=True,
                                protected=() if scratch in writable else (scratch,),
                                ipc_directory=scratch if ipc else None, shm_name=shm_name,
                                network=grants.get('experiment_network') is True)
        invocation = [*argv, '-B', '-E', '-s', str(script), *command[len(argv)+1:]]
        bootstrap = 'umask 077; exec "$@"'
        wait_for_receipt = managed or shm_name is not None
        if wait_for_receipt:
            # The bridge sends one newline after process.json and any SHM
            # marker are durable. EOF must never start the experiment.
            bootstrap = 'read -r && exec </dev/null || exit 125; ' + bootstrap
        argv = ['/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', f'HOME={scratch}', f'TMPDIR={scratch}',
                f'XDG_RUNTIME_DIR={scratch}', 'PYTHONDONTWRITEBYTECODE=1', 'LANG=en_US.UTF-8',
                *([f'SCIBRANCH_SHM_NAME={shm_name}'] if shm_name else []),
                *prefix, '/bin/bash', '--noprofile', '--norc', '-c', bootstrap, 'scid-local', *invocation]
        if shm_name is not None:
            directory = experiments.Records(frozen).directory(accepted['call_id'])
    except BaseException as error:
        try:
            shutil.rmtree(view)
        except OSError as cleanup_error:
            raise error from cleanup_error
        raise

    published = False

    def publish_shm():
        nonlocal published
        from . import atomic_files
        atomic_files.publish_bytes(directory / SHM_PENDING, shm_name.encode('ascii'))
        published = True

    def finish(returncode, cleanup, complete):
        if not cleanup:
            return
        try:
            # A terminated resource tracker may leave a named object behind.
            if published:
                _retire_shm(directory, shm_name, unlink=returncode is not None)
        finally:
            shutil.rmtree(view)
    finish.wait_for_receipt = wait_for_receipt
    if shm_name is not None:
        finish.mac_shm_binding = _shm_binding(directory, shm_name)
        finish.publish_shm = publish_shm
    return argv, str(run), finish
