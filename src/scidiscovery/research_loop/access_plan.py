"""Host-only preview of scientific workspace requirements, before sandbox compilation."""
from dataclasses import dataclass
from pathlib import Path

from . import accepted_prefix, shared_input_views as views

# These slots describe generated materials only. A writable parent does not
# protect controls that will be published later. Keep exclusions explicit.
SCIENTIFIC_SLOTS = ('work', 'artifacts', 'experiments')
AUTHOR_TASK = 'inputs/science-task.json'
CONTROL_FILES = ('science-task.json', 'conclusion.json', 'science-result.schema.json',
    'work/experiment-config.json', 'work/science-resume.json',
    'work/author-closeout-science.json', 'work/author-closeout-facts.json',
    'author-closeout-facts.json', 'work/.scid-budget-notice.py')


def code_draft_writable(job, native, workspace_write):
    return workspace_write and (job['role'] == 'W' or (
        job.get('project') is None and job['role'] in {'A', 'E'}
        and native.get('experiment_launcher') is not None))


@dataclass(frozen=True)
class HistoryScope:
    """The public view may grow. Its root alone never authorizes a directory grant."""
    root: Path
    count: int
    cutoff: int


@dataclass(frozen=True)
class AccessPlan:
    """Requested slots and exclusions must be enforced together, including absent names."""
    inputs: tuple[views.InputBinding, ...]
    history: HistoryScope | None
    write_slots: tuple[Path, ...]
    protected: tuple[Path, ...]
    live_readonly: tuple[Path, ...]


def retained_sources(work, entries):
    """A same-attempt output has an Author binding even without a wake."""
    return {entry.source for entry in entries if views.local_wake_binding(work, entry)
            or entry.kind == 'author' and entry.source == entry.destination}


def retained_script(work, entry, selected):
    """An Author's script can itself be a prior retained scientific output."""
    retained = work / 'work/retained-experiments'
    if (entry.kind != 'author' or entry.source not in selected or not entry.source.is_relative_to(retained)
            or not entry.destination.is_relative_to(retained)):
        return False
    source = entry.source.relative_to(retained).parts
    destination = entry.destination.relative_to(retained).parts
    return (len(source) >= 3 and source[1] == 'outputs' and '..' not in source
            and len(destination) == 2 and destination[1] == source[-1])


def preview(sources, *, code_mounts, workspace):
    """Plan a native workspace without expanding partial selections or editing the tree."""
    from .experiments import UnsupportedExecution

    job, work = sources['job'], sources['work']
    if workspace not in ('workspace-write', 'read-only') or job.get('role') not in {'H', 'W', 'A', 'E'}:
        raise UnsupportedExecution('Unknown workspace or role')
    project = job.get('project')
    if project is not None:
        from . import project_layout
        if (sources.get('policy') or {}).get('project') != project:
            raise UnsupportedExecution('Project layout differs from the frozen policy')
        project_layout.code_roots(project, work)
    target = sources['target']
    if not target.is_absolute() or '..' in target.parts or target == Path('/'):
        raise UnsupportedExecution('Invalid logical workspace target')
    writable = workspace == 'workspace-write'
    slots = [work / name for name in SCIENTIFIC_SLOTS] if writable else []
    if code_draft_writable(job, sources['native'], writable):
        if project is None:
            slots.append(work / 'code')
        else:
            slots.extend(work / 'project' / name for name in project['editable'])
    live = tuple(work / 'work' / name for name in views.DYNAMIC_ROOTS)
    protected = tuple(work / name for name in (*CONTROL_FILES, 'work/budget-status.json', 'inputs'))
    inputs = []
    history = None
    entries = views.input_plan_from_facts(sources, code_mounts=code_mounts)
    if target != work:
        # The binding owner already checked every destination under target.
        entries = tuple(views.InputBinding(work / entry.destination.relative_to(target), entry.source, entry.kind)
                        for entry in entries)
    selected = retained_sources(work, entries)
    for entry in entries:
        if entry.kind == 'history_prefix':
            prefix = accepted_prefix.for_job(job)
            history = HistoryScope(entry.source, prefix['count'], prefix['cutoff'])
            continue
        if not entry.source.is_absolute() or '..' in entry.source.parts:
            raise UnsupportedExecution('Expected an absolute input source without traversal')
        # Local outputs already occupy their author display path. The retained
        # tree is read-only even when the enclosing work slot is writable.
        in_place = (entry.kind == 'author' and entry.source == entry.destination
                    and entry.source.is_relative_to(work / 'work/retained-experiments'))
        if not in_place and not retained_script(work, entry, selected) and not views.local_wake_binding(work, entry) and any(
                entry.source.is_relative_to(slot) or slot.is_relative_to(entry.source) for slot in slots):
            raise UnsupportedExecution('Input source overlaps a requested write slot')
        if entry.kind == 'author' and entry.destination == work / 'science-task.json':
            # No overlay mounts on Darwin. Keep the sealed control file intact.
            entry = views.InputBinding(work / AUTHOR_TASK, entry.source, 'author_task')
        inputs.append(entry)
    return AccessPlan(tuple(inputs), history, tuple(slots), protected, live)
