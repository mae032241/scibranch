"""A task-local project tree with controlled links to shared data and writable slots."""
from pathlib import Path
import shutil

from . import project_layout, shared_input_views as views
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
        original = views._exact(base / parent)
        planned = children.get(parent, set())
        if original.exists():
            planned.update(p.name for p in original.iterdir() if p.name.casefold() != '.git')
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
                    source = source.resolve(strict=True)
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


def agent_entries(sources, *, writable, context):
    work, job = sources['work'], sources['job']
    project = job['project']
    base = views._exact(project['base_root'])
    if (sources['root'].is_relative_to(base) or base.is_relative_to(sources['root'])
            or Path.home().resolve().is_relative_to(base)):
        raise UnsupportedExecution('Project overlaps the instance or home directory')
    return bindings(project, work / 'inputs/project', code=work / 'project' if writable else None,
                    scratch=scratch_root(work, sources['native']['intent'].get('attempt', 0)),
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
