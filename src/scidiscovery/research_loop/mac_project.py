"""A task-local project tree with controlled links to shared data and writable slots."""
from pathlib import Path
import shutil
import stat
import tempfile

from scidiscovery.archive_io import fsync_directory

from . import atomic_files, contracts, project_layout, shared_input_views as views
from .experiments import UnsupportedExecution
from .mac_paths import collision_key


def bindings(project, destination, *, code, scratch, artifacts, context, frozen=False):
    """Map a verified base, selected code and independent writable directories."""
    base = views._exact(project['base_root'])
    excluded = [*project['scratch'], *project['outputs']]
    if code is not None:
        excluded.extend(project['editable'])
    project_layout.verify_base(project, context=context, exclude=excluded)
    overlays = {}
    for name in excluded:
        if name in project['editable']:
            source = views._exact(code / name)
            if frozen and not source.exists():
                (destination / name).mkdir(parents=True)
                overlays[Path(name)] = None
                continue
            if not source.is_dir():
                raise UnsupportedExecution('Missing declared project code directory')
        elif name in project['scratch']:
            source = views._project_directory(scratch / name)
        else:
            source = views._project_directory(artifacts / 'project' / name)
        overlays[Path(name)] = source

    # Include untracked base data, never Git controls or the physical originals
    # hidden behind editable, scratch or output directories.
    split = {p for name in overlays for p in name.parents}
    hidden = {collision_key(p) for p in overlays}
    children = {}
    for name in (*overlays, *split):
        if name != name.parent:
            children.setdefault(name.parent, set()).add(name.name)
    pending = [Path('.')]
    while pending:
        parent = pending.pop()
        planned = children.get(parent, set())
        try:
            original = views._exact(base / parent)
            if original.exists():
                planned.update(p.name for p in original.iterdir() if p.name.casefold() != '.git')
        except (OSError, RuntimeError) as error:
            raise UnsupportedExecution(f'Project overlay parent is unavailable: {parent} ({type(error).__name__})') from error
        if len({collision_key(child) for child in planned}) != len(planned):
            raise UnsupportedExecution('Ambiguous project name on macOS')
        for child in sorted(planned):
            if context is not None:
                context.remaining_seconds()
            name = parent / child
            if name in split:
                pending.append(name)
                continue
            if name in overlays and overlays[name] is None:
                continue
            source = overlays.get(name)
            if source is None:
                source = base / name
                if source.is_symlink():
                    # Untracked aliases may only select data already in the base
                    # view. Never grant the whole base or a hidden physical slot.
                    try:
                        source = source.resolve(strict=True)
                    except (OSError, RuntimeError) as error:
                        raise UnsupportedExecution(f'Project link cannot be resolved: {name} ({type(error).__name__})') from error
                    if not source.is_relative_to(base) or source == base:
                        raise UnsupportedExecution('Project link escapes the visible base')
                    key = collision_key(source.relative_to(base))
                    if '.git' in key.parts or any(key.is_relative_to(p) or p.is_relative_to(key) for p in hidden):
                        raise UnsupportedExecution('Project link overlaps a hidden directory')
                source = views._exact(source)
            yield views.InputBinding(destination / name, source,
                                     'project_slot' if name in overlays else 'project_base')


def scratch_root(work, attempt):
    # Outside the general work slot, so a worker cannot seed a later attempt.
    return work / f'project-scratch-{attempt:03d}'


def _scratch_identity(work, scratch):
    try:
        info = scratch.lstat()
    except FileNotFoundError as error:
        raise UnsupportedExecution('Registered project scratch directory is missing') from error
    if not stat.S_ISDIR(info.st_mode):
        raise UnsupportedExecution('Project scratch must be an ordinary directory')
    return dict(workspace=views._identity(work), name=scratch.name,
                directory=[info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None)])


def _scratch_registration(root, work, scratch, *, prepare):
    """Only the launch owner may finish a staged publication under the node lease."""
    pin = views._exact(views._binding(root, work).parent / (scratch.name + '.json'))
    if pin.exists():
        # Previous releases pinned already published directories directly.
        expected = contracts.read(contracts.regular(pin))
    else:
        store = views._exact(pin.with_suffix('.slot'))
        staged = store / scratch.name
        if store.exists():
            expected = contracts.read(contracts.regular(views._exact(store / pin.name)))
        else:
            if not prepare or views._exact(scratch).exists():
                return False  # Even empty unregistered directories remain ordinary archive data.
            store.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=store.parent) as temporary:
                stage = Path(temporary)
                (stage / scratch.name).mkdir(mode=0o700)
                expected = _scratch_identity(work, stage / scratch.name)
                atomic_files.publish_bytes(stage / pin.name, contracts.json_bytes(expected))
                atomic_files.rename_exclusive(stage, store)
                fsync_directory(store.parent)
        if prepare and not views._exact(scratch).exists():
            if _scratch_identity(work, staged) != expected or any(staged.iterdir()):
                raise UnsupportedExecution('Staged project scratch directory changed')
            atomic_files.rename_exclusive(staged, scratch)
            fsync_directory(work)
            fsync_directory(store)
            return True
    if expected != _scratch_identity(work, scratch):
        raise UnsupportedExecution('Project scratch directory changed')
    return True


def registered_scratch(root, work, scratch):
    return _scratch_registration(root, work, scratch, prepare=False)


def check_previous_readers(sources, registered):
    """Only withdraw a ready view owned by an earlier attempt of this job."""
    from . import execution, experiment_client, experiments, host_clock, runtime

    root, work, job = sources['root'], sources['work'], sources['job']
    records = sources['native']['records']
    slots = (views.task_project(job) or {}).get('scratch', ())
    if len(records) < 2:
        raise ValueError('Input registration has no previous attempt')
    if slots:
        targets = {name: registered.get(str(work / 'inputs/project' / name), [None])[0] for name in slots}
        previous = next((number for number in range(len(records) - 1)
                         if all(path == str(scratch_root(work, number) / name)
                                for name, path in targets.items())), None)
        if previous is None or not registered_scratch(root, work, scratch_root(work, previous)):
            raise ValueError('Input registration differs from the accepted project attempts')
    else:
        # A view without per-attempt slots may have been reused across
        # continuations. Its most recent reader owns the retirement gate.
        previous = len(records) - 2
    binding = execution.identity_from_chain(root, job['step'], records, previous)
    probe = runtime.probe_interruption(records[previous], binding, current_boot=host_clock.boot_id())
    if probe['status'] != 'stopped':
        raise ValueError(f"Cannot retire project inputs: {probe['reason']}")

    # Local Python runs in a separate session and reads through work/inputs.
    # Remote submissions have no such reader and need no reconciliation here.
    config = (sources.get('policy') or {}).get('execution_config') or {}
    if config.get('executor') == 'local_execution:command':
        directory = experiment_client._record_directory_from_facts(root, job['step'], job)
        for call in experiments.Records(dict(record_dir=str(directory))).calls():
            path = call / 'process.json'
            if path.exists():
                identity = contracts.read(contracts.regular(path))
                if not runtime.bound_group_stopped(identity, dict(path=str(call / 'accepted.json'))):
                    raise ValueError(f'Cannot retire project inputs: Local reader {call.name} may be active')


def agent_entries(sources, *, writable, context):
    work, job = sources['work'], sources['job']
    project = job['project']
    base = views._exact(project['base_root'])
    key = collision_key(base)
    instance = collision_key(sources['root'])
    if (instance.is_relative_to(key) or key.is_relative_to(instance)
            or collision_key(Path.home().resolve()).is_relative_to(key)):
        raise UnsupportedExecution('Project overlaps the instance or home directory')
    scratch = scratch_root(work, sources['native']['intent'].get('attempt', 0))
    if project['scratch'] and not _scratch_registration(sources['root'], work, scratch, prepare=True):
        raise UnsupportedExecution('Refusing to reuse an unregistered project scratch directory')
    return bindings(project, work / 'inputs/project', code=work / 'project' if writable else None,
                    scratch=scratch,
                    artifacts=work / 'artifacts', context=context)


def experiment(project, run, export, output, scratch, context):
    """Build the same relative tree with frozen code and call-private outputs."""
    run.mkdir()
    read = set()
    editable = {run / name for name in project['editable']}
    for entry in bindings(project, run, code=export, scratch=scratch, artifacts=output, context=context, frozen=True):
        if entry.destination in editable:
            # Python resolves script and module filenames through directory
            # links. Keep the bounded frozen code tree inside the run so paths
            # relative to __file__ still address the selected project view.
            entry.destination.mkdir(parents=True)
            inventory = views._Inventory(context)
            inventory.reject_links = True
            spellings = {}
            for source, _ in inventory.walk(entry.source):
                relative = source.relative_to(entry.source)
                # The export can be case-sensitive even if TMPDIR is not.
                for path in (relative, *relative.parents):
                    if spellings.setdefault(collision_key(path), path) != path:
                        raise UnsupportedExecution('Ambiguous frozen project path on macOS')
                target = entry.destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(source, target)
            continue
        entry.destination.parent.mkdir(parents=True, exist_ok=True)
        entry.destination.symlink_to(entry.source)
        read.add(entry.source)
    return read
