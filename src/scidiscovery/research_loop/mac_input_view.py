"""Host-side projection of accepted inputs for a native macOS workspace."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from scidiscovery.archive_io import fsync_directory

from . import accepted_prefix, atomic_files, contracts, originals, shared_input_views as views
from .access_plan import HistoryScope, retained_script, retained_sources
from .experiments import UnsupportedExecution
from .mac_paths import collision_key, overlaps_system, shared_temporary


def history_nodes(sources, plan, *, context=None):
    return _history(sources, plan, context)[0]


def _history(sources, plan, context):
    """Bind sealed node directories only. Mutable branch indexes are separate.

    Walk the accepted ordinal index, never the live public directory. A fork's
    public view belongs to the new branch but each node retains its origin.
    """
    root, job, work = sources['root'], sources['job'], sources['work']
    if job.get('formal_review'):
        if plan.history is not None:
            raise ValueError('Formal review cannot inherit a public history scope')
        return (), (), None
    prefix = accepted_prefix.for_job(job)
    public = accepted_prefix.visibility(root, prefix)
    if plan.history != HistoryScope(public, prefix['count'], prefix['cutoff']):
        raise ValueError('History scope changed after planning')
    ordinals = root / accepted_prefix.MEMBERS / public.name / 'ordinals'
    nodes = []
    members = []
    steps = set()
    tip = prefix['tip']
    if (tip is None) != (prefix['count'] == 0):
        raise ValueError('History tip disagrees with prefix count')
    for ordinal in range(1, prefix['count'] + 1):
        if context is not None:
            context.remaining_seconds()
        record = views._exact(ordinals / f'{ordinal:09d}.json')
        binding = contracts.read(contracts.regular(record))
        step, origin = binding['step'], binding['origin_identity']
        if type(step) is not int or step in steps or not 0 < step <= prefix['cutoff']:
            raise ValueError('Invalid history step in the accepted prefix')
        steps.add(step)
        key = originals.identity_key(origin)
        views._exact(accepted_prefix._member_path(root, prefix, origin, step))
        member = accepted_prefix.member(root, prefix, step, origin=origin)
        relative = Path('nodes') / key / f'{step:03d}'
        index = relative / 'index.json'
        if member['ordinal'] != ordinal or member['navigation']['path'] != index.as_posix():
            raise ValueError('History ordinal or navigation path changed')
        path = contracts.regular(views._exact(public / index))
        if path.stat().st_size != member['navigation']['size_bytes']:
            raise ValueError('History navigation size changed')
        if ordinal == prefix['count'] and (tip['step'] != step or tip['origin_identity'] != origin
                or tip['navigation'] != member['navigation']):
            raise ValueError('History tip changed')
        nodes.append(views.InputBinding(work / 'inputs/history' / relative, path.parent, 'history_node'))
        members.append(dict(step=step, origin_identity=origin, ordinal=ordinal,
                            navigation=member['navigation'], scientific_event=member.get('scientific_event')))
    return tuple(nodes), members, prefix


def _source_id(path):
    """Retain identity, including the generation of an ordinary file."""
    info = views._exact(path).lstat()
    if stat.S_ISDIR(info.st_mode):
        return [info.st_dev, info.st_ino]
    return _file_id(info)


def _file_id(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Input source must be an ordinary file or directory')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _logical_input(work, path):
    if '..' in path.parts or not path.is_relative_to(work):
        return False
    parts = path.relative_to(work).parts
    return ((len(parts) >= 2 and parts[0] == 'inputs') or
            (len(parts) >= 4 and parts[:2] == ('work', 'retained-experiments')) or
            views.wake_output(work, path))


def _layout(work, entries, *, attempt=0):
    """Validate the complete logical tree before touching the workspace."""
    base = work / 'inputs'
    dirs = {base}
    leaves = {}
    names = {}
    entries = tuple(entries)
    selected = retained_sources(work, entries)
    for entry in entries:
        path, source = entry.destination, entry.source
        if not _logical_input(work, path) or path in leaves or work.is_relative_to(source):
            raise ValueError('Invalid or overlapping input binding')
        if source == path or views.local_wake_binding(work, entry) or retained_script(work, entry, selected):
            contracts.regular(views._exact(source))
        elif source.is_relative_to(work):
            base_view = work / 'inputs/project'
            if entry.kind != 'project_slot' or not path.is_relative_to(base_view) or path == base_view:
                raise ValueError('Invalid or overlapping input binding')
            relative = path.relative_to(base_view)
            from . import mac_project
            if source not in {root / relative for root in
                              (work / 'project', mac_project.scratch_root(work, attempt), work / 'artifacts/project')}:
                raise ValueError('Project link differs from the declared relative directory')
        leaves[path] = source
        dirs.update(p for p in path.parents if p != work and p.is_relative_to(work))
    if dirs.intersection(leaves):
        raise ValueError('Input link cannot contain other bindings')
    for path in [*dirs, *leaves]:
        key = collision_key(path)
        if names.setdefault(key, path) != path:
            raise ValueError('Ambiguous input name on macOS')
    # build_job reserves an empty artifacts directory for every parent.
    for parent in tuple(dirs):
        if parent.parent == base / 'parents' and parent.name.isdecimal():
            reserved = parent / 'artifacts'
            if reserved.exists() and reserved not in leaves:
                dirs.add(reserved)
    return dirs, leaves


def _inventory(base, leaves, dirs):
    """Walk only real directories. Never descend through a registered link."""
    directories, pending = {}, [base]
    while pending:
        parent = pending.pop()
        directories[str(parent)] = views._identity(parent)
        for child in parent.iterdir():
            if child in leaves:
                continue
            if child not in dirs or not stat.S_ISDIR(child.lstat().st_mode):
                raise ValueError('Unregistered workspace input')
            pending.append(child)
    # The host can publish additional results here while the Agent runs.
    # Pin each selected ancestor without claiming unrelated live siblings.
    for directory in dirs:
        if not directory.is_relative_to(base):
            directories[str(directory)] = views._identity(views._exact(directory))
    return directories


def _link_id(path, source):
    info = path.lstat()
    if (not stat.S_ISLNK(info.st_mode) or info.st_nlink != 1 or os.readlink(path) != str(source)):
        raise ValueError('Registered input link changed')
    return [info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None), info.st_mtime_ns]


def _check_link(path, identity, source):
    if _link_id(path, source) != identity:
        raise ValueError('Registered input link changed')


def _owned_directory(work, path):
    # Dynamic roots have their own persistent identity in binding.json.
    return (work / 'inputs' in path.parents or any(
        work / 'work' / name in path.parents for name in ('retained-experiments', 'execution-results')))


def _created_directories(record, base, directories):
    # Older registrations cannot establish ownership of any directory.
    created = set(map(Path, record.get('created', ())))
    if not created <= directories or any(not _owned_directory(base.parent, p) or '..' in p.parts for p in created):
        raise ValueError('Invalid input directory ownership')
    return created


def _staged_directories(store, created, identities):
    for i, directory in enumerate(sorted(created)):
        staged = store / f'dir-{i}'
        if os.path.lexists(staged):
            if (os.path.lexists(directory) or views._identity(staged) != identities[str(directory)]
                    or any(staged.iterdir())):
                raise ValueError('Staged input directory changed')
            yield directory, staged


def prepare_links(root, work, entries, *, attempt=0, project_owner=None, compiler_entries=()):
    """Publish under the node lease, before launching any untrusted process.

    Stage both directory and link identities before moving them. Resume the
    same declaration or withdraw a verified unfinished layout on an attempt
    change. A ready view must never be retargeted under live readers.
    """
    work = views._exact(work)
    dirs, leaves = _layout(work, entries, attempt=attempt)
    base = work / 'inputs'
    store = views._exact(views._binding(root, work).parent / 'mac-inputs')
    manifest = store / 'bindings.json'
    ready = store / 'ready'
    sources = {str(path): [str(source), _source_id(source)] for path, source in leaves.items()}
    compiled = {}
    for item in compiler_entries:
        path = work / item['material']['path']
        if path not in leaves:
            raise ValueError('Author compiler has no selected display')
        compiled[str(path)] = dict(compiler=item['compiler'], source=str(leaves[path]))
    record = None
    if store.exists():
        record = contracts.read(contracts.regular(views._exact(manifest)))
        retiring = os.path.lexists(store / 'retiring')
        if retiring or record['sources'] != sources or record.get('compiled', {}) != compiled:
            if not retiring and os.path.lexists(ready):
                if project_owner is None or record.get('attempt', 0) >= attempt:
                    raise ValueError('Input registration differs from the accepted view')
                from . import mac_project
                mac_project.check_previous_readers(project_owner, record['sources'])
            _retire_links(work, store, record, legacy_indexes=None)
            record = None
    if record is None:
        created = set()
        for directory in sorted(dirs):
            if not views._exact(directory).exists():
                if _owned_directory(work, directory):
                    created.add(directory)
                else:
                    directory.mkdir(mode=0o700)
        directories = _inventory(base, leaves, dirs - created)
        for path, source in leaves.items():
            if source != path and os.path.lexists(path):
                raise ValueError('Input destination already occupied')
        store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=store.parent) as temporary:
            stage = Path(temporary)
            for i, directory in enumerate(sorted(created)):
                staged = stage / f'dir-{i}'
                staged.mkdir(mode=0o700)
                directories[str(directory)] = views._identity(staged)
            links = {}
            for i, path in enumerate(sorted(leaves)):
                if leaves[path] != path:
                    staged = stage / str(i)
                    staged.symlink_to(leaves[path])
                    links[str(path)] = _link_id(staged, leaves[path])
            record = dict(version=2, links=links, workspace=views._identity(work), directories=directories,
                          created=sorted(map(str, created)), sources=sources, compiled=compiled, attempt=attempt)
            atomic_files.publish_bytes(stage / manifest.name, json.dumps(record, sort_keys=True).encode())
            stage.rename(store)
            fsync_directory(store.parent)
    links = record.get('links', {})
    if (set(record) - {'version', 'links', 'workspace', 'directories', 'created', 'sources', 'compiled', 'attempt'}
            or set(links) != {str(p) for p, source in leaves.items() if p != source}
            or record.get('version') != 2 or record['workspace'] != views._identity(work)
            or record['sources'] != sources or set(map(Path, record['directories'])) != dirs):
        raise ValueError('Input registration differs from the accepted view')
    created = _created_directories(record, base, dirs)
    published = os.path.lexists(ready)
    if published:
        contracts.regular(views._exact(ready))
    else:
        for directory, staged in _staged_directories(store, created, record['directories']):
            if views._identity(directory.parent) != record['directories'][str(directory.parent)]:
                raise ValueError('Input parent changed before publication')
            atomic_files.rename_exclusive(staged, directory)
            fsync_directory(directory.parent)
            fsync_directory(store)
    if record['directories'] != _inventory(base, leaves, dirs):
        raise ValueError('Input registration differs from the accepted view')
    for i, path in enumerate(sorted(leaves)):
        source = leaves[path]
        if source == path:
            continue
        staged = store / str(i)
        identity = links[str(path)]
        if not published and os.path.lexists(staged):
            _check_link(staged, identity, source)
            atomic_files.rename_exclusive(staged, path)
            fsync_directory(path.parent)
            fsync_directory(store)
        _check_link(path, identity, source)
    if not published:
        atomic_files.publish_bytes(ready, b'')


def _index_files(directory, context):
    """Inventory only the two replace-on-publish index families."""
    table = directory / 'breadth-table.json'
    yield contracts.regular(views._exact(table))
    entities = directory / 'entities'
    if os.path.lexists(entities):
        inventory = views._Inventory(context)
        inventory.reject_links = True
        views._identity(entities)
        for path, _ in inventory.walk(entities):
            if path.name != 'value.json' or path.relative_to(entities).parts[0] not in {'candidate', 'work'}:
                raise ValueError('Unexpected history entity page')
            yield path


def _load_indexes(store, prefix, context, *, allow_shared=False):
    record = contracts.read(contracts.regular(views._exact(store / 'index.json')))
    actual = {}
    for path in _index_files(store, context):
        info = path.lstat()
        if not allow_shared and info.st_nlink != 1:
            raise ValueError('Frozen history index has a hard link')
        actual[str(path.relative_to(store))] = _file_id(info)
    if record != dict(prefix=prefix, files=actual):
        raise ValueError('Frozen history indexes changed')
    return actual


@contextmanager
def _stage_indexes(store, prefix, frozen):
    store.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store.parent) as temporary:
        stage = Path(temporary)
        yield stage
        record = dict(prefix=prefix, files=frozen)
        atomic_files.publish_bytes(stage / 'index.json', json.dumps(record, sort_keys=True).encode())
        atomic_files.rename_exclusive(stage, store)
        fsync_directory(store.parent)


def _copy_indexes(store, prefix, source, files, context):
    """Publish independent read-only inodes, including across volumes."""
    frozen = {}
    with _stage_indexes(store, prefix, frozen) as stage:
        for name, identity in files:
            target = stage / name
            atomic_files.copy_original(source / name, target, size_bytes=identity[2], context=context)
            frozen[name] = _source_id(target)
    return frozen


def _restore_indexes(root, store, prefix, members, snapshot, context):
    """Reproduce the public projection from this job's immutable cut only."""
    from . import execution_recovery
    branch = prefix['branch']
    if not snapshot or len(members) != prefix['count']:
        raise ValueError('Missing original history snapshot or accepted members')
    if snapshot.get('origin_identity') != branch or 'source' in snapshot:
        raise ValueError('History snapshot differs from the accepted branch')
    local = originals.NodeSource(branch, 1, str(root), root)
    inherited = None
    entities = {}
    references = {}
    expected = 'host-history/breadth-initial.json'
    recovery = Path(snapshot['path']).is_relative_to(execution_recovery.DIRECTORY)
    for member in members:
        ref = member.get('scientific_event')
        if not ref:
            raise ValueError('Missing accepted scientific event for history reconstruction')
        origin, step = member['origin_identity'], member['step']
        if origin == branch:
            owner = local
        else:
            if inherited is None:
                manifest = originals._manifest(root)
                if manifest is None:
                    raise ValueError('Missing original fork history')
                inherited = originals._source_snapshot(root, manifest)
            owner = originals._snapshot_source(root / originals.FORK_DIRECTORY, inherited, origin, step)
        event = contracts.read(originals.resolve_ref(owner, ref, context=context))
        cut = event['head_updates']['prefix']
        if (event['kind'] != 'scientific_seal' or event['step'] != step or cut['branch'] != origin
                or cut['count'] != member['ordinal'] or cut['tip']['navigation'] != member['navigation']):
            raise ValueError('History event differs from its accepted member')
        if member is members[-1] and origin != branch and recovery:
            # A child starts with its own seed even when its last public
            # node belongs to an ancestor. Recovery never republishes it.
            originals.resolve_ref(local, snapshot, context=context)
            snapshot = dict(path=expected, origin_identity=branch)
        if member is members[-1] and origin == branch:
            published = event['head_updates']['search_ref']
            if recovery:
                # Same-call reconciliation advances search_ref without
                # republishing the public pages owned by the seal.
                originals.resolve_ref(local, snapshot, context=context)
                snapshot = published
            if cut != prefix or published != snapshot:
                raise ValueError('History snapshot differs from the accepted tip')
            expected = f'native-evidence/{step:03d}/breadth-snapshot.json'
        for name, change in event['index_updates'].items():
            if not name.startswith(('search/candidate/', 'search/work/')):
                continue
            _, kind, key = name.split('/', 2)
            row = change['current']
            if kind == 'candidate':
                if owner.inherited:
                    from . import accepted_search, candidate_refs
                    canonical = candidate_refs.origin_candidate(row['origin_identity'], row['observation']['id'])
                    key = accepted_search.key('candidate', canonical).split('/', 2)[2]
                    row = dict(row, observation=dict(row['observation'], id=canonical))
                if row.get('public_reference') is not None:
                    key = row['public_reference']
                    if member is members[-1] and not owner.inherited:
                        references[row['observation']['id']] = key
            path = accepted_prefix._key_file(Path('entities') / kind, key)
            entities[path] = accepted_prefix._public_entity(kind, row)
    if snapshot.get('path') != expected or 'source' in snapshot:
        raise ValueError('Missing original history snapshot for this prefix')
    summary = contracts.read(originals.resolve_ref(local, snapshot, context=context))
    frozen = {}
    with _stage_indexes(store, prefix, frozen) as stage:
        accepted_prefix._publish_breadth(stage, summary, branch=branch, candidate_references=references)
        table = stage / 'breadth-table.json'
        table.chmod(0o400)
        frozen[table.name] = _source_id(table)
        for path, value in entities.items():
            if context is not None:
                context.remaining_seconds()
            atomic_files.publish_bytes(stage / path, contracts.json_bytes(value))
            frozen[str(path)] = _source_id(stage / path)
    return frozen


def _frozen_indexes(root, work, prefix, public, context, *, members=(), snapshot=None):
    """Pin index generations under the same ledger lock as the publisher."""
    from . import accepted_budget, budget
    parent = views._binding(root, work).parent
    store = views._exact(parent / 'mac-history-v2')
    legacy = parent / 'mac-history'
    if store.exists():
        files = _load_indexes(store, prefix, context)
    elif os.path.lexists(legacy):
        # Never retarget a live registration or replace its original receipt.
        # A retired legacy view may be the only copy of a non-head generation.
        registration = views._exact(parent / 'mac-inputs')
        active = os.path.lexists(registration / 'ready') and not os.path.lexists(registration / 'retiring')
        files = _load_indexes(views._exact(legacy), prefix, context, allow_shared=not active)
        if active:
            store = legacy
        else:
            if registration.exists():
                retire(root, work, legacy_indexes=legacy)
            files = _copy_indexes(store, prefix, legacy, files.items(), context)
    else:
        with budget._ledger_writer(root, context=context) as base:
            if os.path.lexists(root / accepted_prefix.PENDING):
                raise ValueError('Cannot freeze indexes from a different history prefix')
            head = accepted_budget.load(root, base=base)['prefix']
            if head == prefix:
                originals = ((str(path.relative_to(public)), _file_id(path.lstat()))
                             for path in _index_files(public, context))
                files = _copy_indexes(store, prefix, public, originals, context)
            elif head['branch'] != prefix['branch'] or head['count'] <= prefix['count']:
                raise ValueError('Cannot freeze indexes from a different history prefix')
        if head != prefix:
            files = _restore_indexes(root, store, prefix, members, snapshot, context)
    for name in sorted({Path(path).parts[0] for path in files}):
        yield views.InputBinding(work / 'inputs/history' / name, store / name, 'history_index')


def prepare(sources, plan, *, context=None):
    """Materialize logical inputs under the node lease, outside the ledger lock."""
    root, job, work = sources['root'], sources['job'], sources['work']
    if work != contracts.workspace(root, job['step']):
        raise ValueError('Input view belongs to a different workspace')
    nodes, members, prefix = _history(sources, plan, context)
    entries = list(nodes)
    if plan.history is not None:
        entries.extend(_frozen_indexes(root, work, prefix, plan.history.root, context, members=members,
                                       snapshot=job['history'].get('breadth_snapshot')))
    # Only expose an already public parent original when its identity matches.
    originals_by_step = {node.source.name: node.source / 'scientific-original.json' for node in nodes}
    for entry in plan.inputs:
        if entry.kind == 'wake':
            if not entry.destination.is_relative_to(work / 'work/execution-results'):
                raise ValueError('Wake binding escaped the live result directory')
            entries.append(entry)
            continue
        if (sources['author'] is not None and entry.kind in {'author', 'code'}
                and entry.destination.is_relative_to(work / 'work/retained-experiments')):
            entries.append(entry)
            continue
        relative = entry.destination.relative_to(work / 'inputs')
        conclusion = relative.name == 'conclusion.json' and relative.parts[0] == 'parents'
        raw = relative.name == 'scientific-original.json' and relative.parts[0] in {'parents', 'context'}
        if conclusion and entry.kind == 'author':
            # A projected local parent already occupies the exact logical
            # name. Never unlink it or substitute a raw original for it.
            if (entry.destination in sources['projected_parents']
                    and sources['material_paths'][str(entry.destination.relative_to(work))] == entry.destination):
                entries.append(views.InputBinding(entry.destination, entry.destination, entry.kind))
                entry = views.InputBinding(work / 'inputs/author-parents' / relative.parts[1] / relative.name,
                                           entry.source, entry.kind)
        elif len(relative.parts) == 3 and (raw or conclusion and relative.parts[1] in originals_by_step):
            if entry.destination in sources['projected_parents']:
                entries.append(entry)
                continue
            original = originals_by_step.get(relative.parts[1])
            if original is None:
                raise ValueError('Missing public history for the accepted original')
            public = contracts.regular(views._exact(original))
            if not views._exact(entry.source).samefile(public):
                raise ValueError('Public conclusion differs from its accepted original')
            entry = views.InputBinding(entry.destination, public, entry.kind)
        entries.append(entry)
    if views.task_project(job) is not None:
        from . import mac_project
        entries.extend(mac_project.agent_entries(sources, writable=job['role'] == 'W' and bool(plan.write_slots),
                                                 context=context))
    attempt = sources['native']['intent'].get('attempt', 0)
    compiled = [row['item'] for row in (sources['author'] or {}).get('entries', ())
                if row['item']['kind'] == 'compiler_author']
    prepare_links(root, work, entries, attempt=attempt, compiler_entries=compiled,
                  project_owner=sources if attempt else None)
    return tuple(entries)


def registered(root, work):
    return os.path.lexists(views._binding(root, work).parent / 'mac-inputs')


def load_wake_originals(root, job, *, input_policy):
    """Acquire accepted selections once for this operation, independent of the links."""
    work = contracts.workspace(root, job['step'])
    native = views._load_native_facts(root, job, input_policy=input_policy)
    selected = {}
    for source, name in views._load_wake_facts(root, job, native):
        if selected.setdefault(work / name, source) != source:
            raise ValueError('Wake output has conflicting accepted originals')
    return selected


def load_client_wake(root, job, work):
    store = views._exact(views._binding(root, work).parent / 'mac-inputs')
    record = contracts.read(contracts.regular(views._exact(store / 'bindings.json')))
    return store, record, load_wake_originals(root, job, input_policy=None)


def observe_wake_output(work, path, wake):
    if wake is None or path not in wake[2]:
        raise ValueError('Unselected wake output')
    store, record, selected = wake
    if os.path.lexists(store / 'retiring'):
        raise ValueError('Input view is being retired')
    contracts.regular(views._exact(store / 'ready'))
    _check_registered_material(record, work, path, selected[path], allow_missing=False)
    return selected[path]


def verify_material(root, work, path, original, *, preparing=False, require_registration=False):
    """Check one logical name against an independently selected original.

    Check a direct material link or a project slot at its registered root.
    Callers inspect the independently selected original, never the symlink.
    """
    store = views._exact(views._binding(root, work).parent / 'mac-inputs')
    if not require_registration and not store.exists():
        views._exact(path)
        return
    retiring = os.path.lexists(store / 'retiring')
    if not preparing:
        if retiring:
            raise ValueError('Input view is being retired')
        contracts.regular(views._exact(store / 'ready'))
    record = contracts.read(contracts.regular(views._exact(store / 'bindings.json')))
    _check_registered_material(record, work, path, original,
                               allow_missing=preparing and (retiring or not os.path.lexists(store / 'ready')))


def _check_registered_material(record, work, path, original, *, allow_missing):
    if record.get('version') != 2 or record['workspace'] != views._identity(work):
        raise ValueError('Input registration belongs to a different workspace')
    parent = path.parent
    while parent != work:
        if not parent.is_relative_to(work) or str(parent) not in record['directories']:
            raise ValueError('Logical input parent changed')
        pruned = (allow_missing and _owned_directory(work, parent)
                  and str(parent) in record.get('created', ()) and not os.path.lexists(parent))
        if not pruned and record['directories'][str(parent)] != views._identity(parent):
            raise ValueError('Logical input parent changed')
        parent = parent.parent
    sources = record['sources']
    if str(path) not in sources:
        raise ValueError('Logical input is not registered')
    source, identity = sources[str(path)]
    source = Path(source)
    if identity != _source_id(source) or not views._exact(original).samefile(source):
        raise ValueError('Input differs from its accepted original')
    if path != source:
        # A new owner can reconstruct the declaration before finishing an
        # interrupted link publication. Evidence always requires readiness.
        if allow_missing and not os.path.lexists(path):
            return
        _check_link(path, record['links'][str(path)], source)


def retire(root, work, *, legacy_indexes=None):
    """Release verified links before export cleanup, only after readers have stopped.

    Keep the per-job index snapshot for later attempts. Never descend into a
    target or remove pre-existing workspace files or directories.
    """
    work = views._exact(work)
    store = views._exact(views._binding(root, work).parent / 'mac-inputs')
    record = contracts.read(contracts.regular(views._exact(store / 'bindings.json')))
    _retire_links(work, store, record, legacy_indexes=legacy_indexes)


def _retire_links(work, store, record, *, legacy_indexes):
    if record.get('version') != 2 or record['workspace'] != views._identity(work):
        raise ValueError('Refusing to retire a different workspace')
    sources = record['sources']
    paths = sorted(map(Path, sources))
    base = work / 'inputs'
    directories = set(map(Path, record['directories']))
    created = _created_directories(record, base, directories)
    if (any(not _logical_input(work, p) for p in paths)
            or any(not p.is_relative_to(work) or '..' in p.parts for p in directories)):
        raise ValueError('Workspace changed before input retirement')
    marker = store / 'retiring'
    started = os.path.lexists(marker)
    if started:
        contracts.regular(views._exact(marker))
    incomplete = not os.path.lexists(store / 'ready')
    staged = set()
    missing = set()
    if incomplete:
        table = work / 'inputs/history/breadth-table.json'
        if legacy_indexes is not None and (str(table) not in sources
                or sources[str(table)][0] != str(legacy_indexes / table.name)):
            raise ValueError('Cannot retire an incomplete input view')
        if set(record['links']) != {name for name, (source, _) in sources.items() if name != source}:
            raise ValueError('Incomplete input registration changed')
        for directory, path in _staged_directories(store, created, record['directories']):
            missing.add(directory)
            staged.add(path)
    else:
        contracts.regular(views._exact(store / 'ready'))
    if started:
        # A previous retirement may have removed some empty descendants.
        missing.update(p for p in created if not os.path.lexists(p))
    observed = _inventory(base, set(paths), directories - missing)
    expected = {p: value for p, value in record['directories'].items() if Path(p) not in missing}
    if observed != expected:
        raise ValueError('Workspace changed before input retirement')
    links = []
    for i, path in enumerate(paths):
        target, identity = sources[str(path)]
        source = Path(target)
        if identity != _source_id(source):
            raise ValueError('Original changed before input retirement')
        if source == path:
            continue
        link_id = record['links'][str(path)]
        if incomplete and os.path.lexists(store / str(i)):
            if os.path.lexists(path):
                raise ValueError('Input destination already occupied')
            path = store / str(i)
            staged.add(path)
        elif started and not os.path.lexists(path):
            continue
        _check_link(path, link_id, source)
        links.append((path, link_id, source))
    markers = {store / 'ready', marker}
    for extra in set(store.iterdir()) - staged - markers - {store / 'bindings.json'}:
        # Both zero-byte markers use publish_bytes. A stopped publisher can
        # leave the temporary name before or just after linking its marker.
        info = extra.lstat()
        if (not re.fullmatch(r'\.scid-[a-z0-9_]{8}\.partial', extra.name)
                or not stat.S_ISREG(info.st_mode) or info.st_size
                or not (info.st_nlink == 1 or info.st_nlink == 2 and any(
                    path.exists() and os.path.samestat(info, path.lstat()) for path in markers))):
            raise ValueError('Unexpected staged input')
    if not started:
        atomic_files.publish_bytes(marker, b'')
    for path, link_id, source in links:
        _check_link(path, link_id, source)
        path.unlink()
        fsync_directory(path.parent)
    for directory in sorted(created, key=lambda p: len(p.parts), reverse=True):
        if str(directory) not in observed:
            continue
        if views._identity(directory) != observed[str(directory)]:
            raise ValueError('Workspace changed during input retirement')
        if not any(directory.iterdir()):
            directory.rmdir()
            fsync_directory(directory.parent)
    with tempfile.TemporaryDirectory(dir=store.parent) as trash:
        store.rename(Path(trash) / 'retired')
        fsync_directory(store.parent)


def _check_writes(plan, context):
    """Every name of a writable inode must itself be writable by this task."""
    inventory = views._Inventory(context)
    inventory.observe_links = True
    readonly = (*plan.protected, *plan.live_readonly)
    links = {}
    for slot in plan.write_slots:
        views._identity(slot)
        for path, identity in inventory.walk(slot):
            count = inventory.link_facts[path]
            if count == 1 or any(path.is_relative_to(root) for root in readonly):
                continue
            expected, names = links.setdefault(identity, (count, set()))
            if count != expected:
                raise UnsupportedExecution('Writable hard link count changed during inventory')
            # Overlapping slots and alternate mount paths can visit one entry twice.
            parent = path.parent.stat()
            names.add((parent.st_dev, parent.st_ino, path.name))
    if any(len(names) != count for count, names in links.values()):
        raise UnsupportedExecution('A writable slot contains an unqualified hard link')


def additional_writes(plan, sources, targets, options, context, *, codex_home=None):
    roots = options.get('sandbox_workspace_write', {}).get('writable_roots', [])
    if not roots:
        _check_writes(plan, context)
        return plan
    job = sources['job']
    if options['workspace'] != 'workspace-write' or job.get('formal_review') or sources.get('author'):
        raise UnsupportedExecution('Additional writable roots conflict with restricted task scope')
    home = Path.home().resolve()
    from . import instance_owner
    protected = {instance_owner._gate_directory().resolve(), sources['root'].resolve(), Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(),
                 (home / '.codex').resolve(), *targets}
    store = sources.get('policy', {}).get('codex_store', {})
    for path in (os.environ.get('CODEX_HOME'), codex_home, store.get('login')):
        if path:
            protected.add(Path(path).expanduser().resolve())
    if job.get('public_root'):
        protected.add(Path(job['public_root']).resolve())
    if job.get('skill_binding'):
        protected.add(Path(job['skill_binding']['root']).resolve())
    if job.get('project'):
        protected.add(Path(job['project']['base_root']).resolve())
    extra = tuple(dict.fromkeys(views._exact(path) for path in roots))
    protected_keys = {collision_key(p) for p in protected}
    home_key = collision_key(home)
    for path in extra:
        key = collision_key(path)
        if (not path.is_dir() or overlaps_system(key) or home_key.is_relative_to(key)
                or shared_temporary(key) and path.stat().st_uid != os.geteuid()
                or any(p.is_relative_to(key) or key.is_relative_to(p) for p in protected_keys)):
            raise UnsupportedExecution('Additional writable directory overlaps a protected location')
    plan = replace(plan, write_slots=(*plan.write_slots, *extra))
    _check_writes(plan, context)
    return plan


# Retained Harbor templates keep their original executor and receipt identity.
DOCKER_EXECUTORS = frozenset({'docker_execution:experiment', 'harbor_execution:experiment'})


def remote_executor(executor, configuration):
    """Dispatch through the frozen adapter only, never through a local script."""
    return executor in DOCKER_EXECUTORS or (
        executor == 'tcad_execution:tcad' and isinstance(configuration, dict)
        and configuration.get('transport') == 'command' and bool(configuration.get('command_config_path'))
        and not configuration.get('socket_path'))


def managed_executor(job, policy):
    from .python_environment import is_python_command
    if job.get('experiment_mode') != 'local' or (policy or {}).get('experiment_mode') != 'local':
        return None
    selected = policy.get('execution_config') or {}
    executor = selected.get('executor')
    if remote_executor(executor, selected.get('configuration')):
        return executor
    if (executor == 'local_execution:command'
            and is_python_command(selected.get('configuration', {}).get('run_argv'))):
        return executor
    return None


@contextmanager
def task_view(sources, *, code_mounts, options, context=None, runtime_targets=(), codex_home=None):
    """Prepare one task under its owner lease, retiring failures before launch."""
    from . import access_plan, budget_notice
    job, work = sources['job'], sources['work']
    managed = managed_executor(job, sources.get('policy')) is not None
    worker = job.get('role') == 'W'
    review = bool(job.get('formal_review'))
    if review and (job.get('role') != 'A' or job.get('purpose') != 'formal_review'):
        raise UnsupportedExecution('Formal review requires a dedicated assessment task')
    # Contracts already bind consultation and report provenance. The runtime
    # checks the requested surfaces, independent of the scheduling reason.
    if job.get('purpose') == 'closeout' and not job.get('closeout_begin'):
        raise UnsupportedExecution('Missing accepted closeout')
    if job.get('final_only') and not (job.get('closeout_begin') or job.get('final_report')):
        raise UnsupportedExecution('Missing final assessment source')
    if job.get('experiment_mode') != 'external' and not managed:
        raise UnsupportedExecution('Unsupported native macOS task or permissions')
    intent = sources['native']['intent']
    launcher = sources['native'].get('experiment_launcher')
    client = managed and sources['author'] is None and intent.get('output_repair') is None
    if launcher is not None:
        from .native import _review_probe_intent, _extract_probe_intent
        if not client or not (worker or _review_probe_intent(job, intent) or _extract_probe_intent(job, intent)):
            raise UnsupportedExecution('Unexpected experiment client for this task')
    plan = access_plan.preview(sources, code_mounts=code_mounts, workspace=options['workspace'])
    if review:
        # The controller already validated the frozen subject. Keep the
        # platform projection within its exact materials and compiler export.
        allowed = {work / row['path'] for row in (*job['global_materials'], *job['direct_materials'])}
        allowed.update(work / destination.relative_to(sources['target'])
                       for _, _, _, destination, _ in sources['review_code'])
        if sources['author'] is not None:
            allowed.add(work / access_plan.AUTHOR_TASK)
        if plan.history is not None or {entry.destination for entry in plan.inputs} != allowed:
            raise UnsupportedExecution('Formal review view differs from its selected inputs')
    attempt = sources['native']['intent'].get('attempt', 0)
    metadata = tuple(budget_notice.metadata_path(work, number) for number in range(attempt + 1))
    protected = (*plan.protected, work / 'work/.turn-input', *metadata,
                 *(budget_notice.metadata_lock_path(path) for path in metadata))
    if views.task_project(job) is not None:
        from . import mac_project
        scratch = mac_project.scratch_root(work, attempt)
        if worker and plan.write_slots and job['project']['scratch']:
            plan = replace(plan, write_slots=(*plan.write_slots, scratch))
        elif not worker:
            protected += (scratch, work / 'artifacts/project')
    if client and (worker or launcher is not None):
        if (options['workspace'] != 'workspace-write' or launcher != work/views.EXPERIMENT_BIN/'exp'
                or not stat.S_ISREG(views._exact(launcher).lstat().st_mode)):
            raise UnsupportedExecution('Managed task requires its task-bound exp launcher')
        protected += (launcher.parent,)
    plan = replace(plan, protected=protected)
    binding = views._load_dynamic_binding(sources['root'], work)
    for slot in plan.write_slots:
        if views.task_project(job) is not None and slot == scratch:
            continue  # mac_project owns creation and pins only fresh scratch directories.
        views._exact(slot).mkdir(mode=0o700, exist_ok=True)
    entries = prepare(sources, plan, context=context)
    try:
        targets = _read_targets(work, entries, plan)
        plan = additional_writes(plan, sources, (*targets, *runtime_targets), options, context,
                                 codex_home=codex_home)
        yield plan, targets
        views._observe_dynamic_binding(sources['root'], work, binding)
    except BaseException:
        retire(sources['root'], work)
        raise


def _read_targets(work, entries, plan):
    if any(path == work or not path.is_relative_to(work) or '..' in path.parts
           for path in (*plan.write_slots, *plan.live_readonly, *plan.protected)):
        raise UnsupportedExecution('Workspace rule is outside the assigned node')
    targets = set()
    for entry in entries:
        source = views._exact(entry.source)
        if not _logical_input(work, entry.destination) or not entry.destination.samefile(source):
            raise UnsupportedExecution('Unverified input view entry')
        if not source.is_relative_to(work):
            if work.is_relative_to(source):
                raise UnsupportedExecution('A read grant would expose the instance')
            targets.add(source)
    return tuple(sorted(targets))


def _registration(root, work, *, preparing_author=False):
    store = views._exact(views._binding(root, work).parent / 'mac-inputs')
    if not store.exists():
        return None, False
    retiring = os.path.lexists(store / 'retiring')
    if retiring:
        contracts.regular(views._exact(store / 'retiring'))
    ready = os.path.lexists(store / 'ready')
    if ready:
        contracts.regular(views._exact(store / 'ready'))
    record = contracts.read(contracts.regular(views._exact(store / 'bindings.json')))
    if record.get('version') != 2 or record['workspace'] != views._identity(work):
        raise ValueError('Inactive experiment input view')
    if (not ready or retiring) and not preparing_author:
        raise ValueError('Inactive experiment input view')
    return record, not ready or retiring


def active_registration(root, work):
    """Science and archive observations require completed publication."""
    return _registration(root, work)[0]


def input_display_check(root, work, *, preparing_author):
    """Check a live display without substituting it for a scientific original."""
    from .access_plan import AUTHOR_TASK
    record, incomplete = _registration(root, work, preparing_author=preparing_author)
    if record is None:
        return None

    def check(path, original):
        _check_registered_material(record, work, path, original, allow_missing=incomplete)

    task = work / AUTHOR_TASK
    directory = None
    if str(task) in record['sources']:
        display = Path(record['sources'][str(task)][0])
        check(task, display)
        directory = display.parent

    def verify(row, original, *, parent=False, framework=False, sources=None):
        path = work / row['path']
        if directory is not None:
            from . import author_closeout
            if author_closeout.omit_input(row['path']):
                if str(path) in record['sources']:
                    raise ValueError('Private recovery control in Author input view')
                return
            # The Author context owner independently checks framework bytes
            # and compiler proofs. Only their registered displays belong here.
            if parent and original == path:
                alternate = work / 'inputs/author-parents' / path.parent.name / path.name
                check(alternate, directory / row['path'])
            elif framework or parent:
                original = directory / row['path']
            elif sources and Path(row['path']).parts[:2] == ('inputs', 'parents'):
                producer = sources.get(int(Path(row['path']).parts[2]), {})
                compiled = producer.get('seal', {}).get('compiled_implementations', ())
                selected = [item for item in compiled if item['material'] == row]
                if selected:
                    # The context owner pins the export with its compiler proof
                    # before publication. The seal independently names it here.
                    proof = record.get('compiled', {}).get(str(path))
                    if len(selected) != 1 or proof is None or selected[0].get('compiler') != proof['compiler']:
                        raise ValueError('Author display differs from its sealed compiler')
                    original = Path(proof['source'])
        check(path, original)
    return verify


def registered_sources(root, work):
    """Recheck the host registration before sharing the view with an experiment."""
    record = active_registration(root, work)
    if record is None:
        raise ValueError('Missing experiment input view')
    targets = {}
    for name, (original, identity) in record['sources'].items():
        logical, source = Path(name), Path(original)
        if not _logical_input(work, logical) or _source_id(source) != identity:
            raise ValueError('Registered experiment input changed')
        if source != logical:
            views._exact(logical.parent)
            _check_link(logical, record['links'][name], source)
        if not logical.is_relative_to(work / 'inputs/project'):
            targets[logical] = source
    return targets
