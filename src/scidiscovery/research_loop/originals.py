"""Exact local and inherited originals; storage location is not authorship.

This module reads exact originals and transported controls. It grants no qualification, authority,
budget, recovery, or native-session continuation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import sys
from pathlib import Path, PurePosixPath

from scidiscovery import archive_io as files

FORK_DIRECTORY = 'host-runtime/fork'
MANIFEST = FORK_DIRECTORY + '/manifest.json'


def relative(value):
    if (not isinstance(value, str) or not value or '\\' in value
            or PurePosixPath(value).is_absolute() or '..' in PurePosixPath(value).parts
            or str(PurePosixPath(value)) != value or value == '.'):
        raise ValueError('Exact canonical relative original path required')
    return value


def identity_key(identity):
    if (not isinstance(identity, dict) or set(identity) != {'goal_id', 'settings_ref'}
            or not isinstance(identity['settings_ref'], dict) or set(identity['settings_ref']) != {'path'}
            or not Path(identity['settings_ref']['path']).is_absolute()):
        raise ValueError('Exact original instance identity required')
    return files.safe_id(identity['goal_id'])

def _json(path):
    path = files.check_path(path)
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError('Original control JSON exceeds its finite parse bound')
    return json.loads(path.read_bytes())


def local_identity(root):
    from . import contracts as c
    root = files.check_path(Path(root).absolute())
    settings = c.settings(root)
    return dict(goal_id=settings['goal_id'], settings_ref=c.record_ref(root / 'settings.json'))


def requires_host_proof_digest(entry):
    return (isinstance(entry, dict)
        and entry.get('visibility') == 'host_proof'
        and isinstance(entry.get('path'), str)
        and entry['path'] not in {'settings.json', 'settings-identity.json'}
        and PurePosixPath(entry['path']).name != 'native.jsonl')


def _valid_content_sha256(value):
    return (isinstance(value, str) and len(value) == 64
        and all(character in '0123456789abcdef' for character in value))


def _manifest(root):
    from . import handoff_state
    state=handoff_state.current(root)
    if state is not None and state.fork_manifest is not None:
        return state.fork_manifest
    root = files.check_path(Path(root).absolute())
    path = root / MANIFEST
    if not path.exists():
        return None
    value = _json(path)
    if (not isinstance(value, dict) or value.get('version') != 2
            or value.get('kind') != 'scientific_fork'
            or 'host_proof_digest_version' in value):
        raise ValueError('Unsupported fork source manifest')
    if state is not None:
        # Publication closes this binding for the controller scope. Absence is
        # never cached: a new fork can still publish its manifest in this scope.
        state.fork_manifest=value
        for row in value.get('prefix_entries',[]):
            state.fork_prefix.setdefault(row['step'],[]).append(row)
    return value


@dataclass(frozen=True)
class SourceSnapshot:
    entries: tuple
    index: dict
    origins: dict
    native_records: dict
    prefix_entries: tuple = ()


def _snapshot(manifest):
    from . import submission_ledger
    if not isinstance(manifest, dict) or 'host_proof_digest_version' in manifest:
        raise ValueError('Unsupported fork source manifest')
    raw_entries = manifest['entries']
    index = _entry_index(raw_entries)
    for entry in raw_entries:
        if submission_ledger.is_excluded_path(relative(entry['path'])):
            raise ValueError('Fork manifest cannot include host-private submission ledger')
        if requires_host_proof_digest(entry):
            if 'content_sha256' not in entry or not _valid_content_sha256(entry['content_sha256']):
                raise ValueError('Fork manifest host proof lost its content digest')
        elif 'content_sha256' in entry and not _valid_content_sha256(entry['content_sha256']):
            raise ValueError('Retained control content identity is malformed')
    entries = tuple(row for row in raw_entries if row.get('visibility') != 'private_snapshot')
    return SourceSnapshot(entries, index, manifest['origins'], manifest.get('native_records', {}),
        tuple(manifest.get('prefix_entries', ())))


def _entry_index(entries):
    index = {}
    seen = set()
    for row in entries:
        key = (identity_key(row['origin_identity']), relative(row['path']))
        versions = index.setdefault(key, [])
        exact = key
        if exact in seen:
            raise ValueError('Repeated original identity in source binding')
        seen.add(exact)
        versions.append(row)
    return {key: tuple(rows) for key, rows in index.items()}


@dataclass(frozen=True)
class NodeSource:
    origin_identity: dict
    step: int
    original_root: str
    storage_root: Path
    entries: tuple[dict, ...] | None = None
    native_record: str | None = None
    snapshot: SourceSnapshot | None = field(default=None, repr=False, compare=False)
    accepted_head: object | None = field(default=None, repr=False, compare=False)
    _index: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    def __post_init__(self):
        if self.snapshot is not None:
            object.__setattr__(self, 'entries', self.snapshot.entries)
            object.__setattr__(self, '_index', self.snapshot.index)
            return
        if self.entries is not None:
            object.__setattr__(self, '_index', _entry_index(self.entries))

    @property
    def inherited(self):
        return self.entries is not None

    @property
    def logical_workspace(self):
        return Path(self.original_root) / 'project/nodes' / f'{self.step:03d}'


def context_root(source):
    """Return the consuming instance from its declared original-storage binding."""
    root=Path(source.storage_root)
    if source.inherited:
        for component in reversed(PurePosixPath(FORK_DIRECTORY).parts):
            if root.name!=component:
                raise ValueError('Inherited source escaped its declared fork storage namespace')
            root=root.parent
    return root


def _source_snapshot(root, manifest):
    from . import handoff_state
    state=handoff_state.current(root)
    if state is not None and state.fork_manifest is manifest:
        if state.fork_snapshot is None:
            state.fork_snapshot=_snapshot(manifest)
        return state.fork_snapshot
    return _snapshot(manifest)


def _prefix_rows(root, manifest, step):
    if manifest is None:return ()
    from . import handoff_state
    state=handoff_state.current(root)
    if state is not None and state.fork_manifest is manifest:
        return state.fork_prefix.get(step,())
    return [row for row in manifest['prefix_entries'] if row['step']==step]


def _source(root, manifest, identity, step, *, snapshot=None):
    snapshot = _source_snapshot(root,manifest) if snapshot is None else snapshot
    return _snapshot_source(Path(root) / FORK_DIRECTORY, snapshot, identity, step)


def _snapshot_source(storage_root, snapshot, identity, step):
    key = identity_key(identity)
    origin = snapshot.origins.get(key)
    if origin is None or origin.get('identity') != identity:
        raise ValueError('Fork original has no exact origin binding')
    return NodeSource(identity, step, origin['original_root'], storage_root,
        snapshot.entries, snapshot.native_records.get(f'{key}:{step}'), snapshot)


def node(root, step):
    from . import handoff_state
    state=handoff_state.current(root)
    if state is not None and step in state.handles:
        return state.handles[step]
    source=_node(root,step)
    if state is not None:state.handles[step]=source
    return source


def node_from_base(root, step, *, base):
    """Select a source using the operation owner's already accepted local identity."""
    from . import accepted_budget
    return node_from_head(root, step, head=accepted_budget.load(root, base=base))


def node_from_head(root, step, *, head):
    """Select a source from an already observed accepted local namespace."""
    from . import handoff_state
    root = files.check_path(Path(root).absolute())
    state = handoff_state.current(root)
    if state is not None and step in state.handles:
        return state.handles[step]
    if type(step) is not int or step < 1:
        raise ValueError('Exact positive logical step required')
    if head.row(f'job/{step:03d}') is not None:
        source = NodeSource(dict(goal_id=head.base['goal_id'],
            settings_ref=dict(path=str(root / 'settings.json'))), step, str(root), root,
            accepted_head=head)
    else:
        manifest = _manifest(root)
        matches = _prefix_rows(root, manifest, step)
        if len(matches) != 1:
            raise ValueError('Scientific node has no unique visible original')
        source = _source(root, manifest, matches[0]['origin_identity'], step)
    if state is not None:
        state.handles[step] = source
    return source


def _node(root, step):
    from . import accepted_budget
    return node_from_head(root, step, head=accepted_budget.read(root))


def selected_source(root):
    manifest = _manifest(root)
    if manifest is None:
        raise ValueError('Instance has no frozen fork source')
    value = manifest['source']
    return _source(root, manifest, value['origin_identity'], value['step'])


def for_origin(root, identity, *, step=1):
    root = Path(root).absolute()
    if (root / 'settings.json').exists() and identity == local_identity(root):
        return NodeSource(identity, step, str(root), root)
    manifest = _manifest(root)
    if manifest is None:
        raise ValueError('Original instance is not bound in this fork')
    return _source(root, manifest, identity, step)


def inherited(root, step):
    from . import handoff_state
    state=handoff_state.current(root)
    if state is not None and step in state.handles:
        return state.handles[step].inherited
    from . import accepted_budget
    head = accepted_budget.read(root)
    manifest = _manifest(root)
    return (bool(_prefix_rows(root,manifest,step))
        and head.row(f'job/{step:03d}') is None)


def inherited_source_from_head(root, step, *, head):
    """Select an optional inherited original using the owner's accepted head."""
    from . import handoff_state
    root = files.check_path(Path(root).absolute())
    state = handoff_state.current(root)
    if state is not None and step in state.handles:
        source = state.handles[step]
        return source if source.inherited else None
    if type(step) is not int or step < 1:
        raise ValueError('Exact positive logical step required')
    current = head.get('current_job')
    if (current is not None and current['step'] == step) or head.row(f'job/{step:03d}') is not None:
        return None
    manifest = _manifest(root)
    matches = _prefix_rows(root, manifest, step)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('Scientific node has no unique visible original')
    source = _source(root, manifest, matches[0]['origin_identity'], step)
    if state is not None:
        state.handles[step] = source
    return source


def dependency(source, step, *, seal_ref=None):
    if source.entries is None:
        return node(source.storage_root, step)
    path = f'native-evidence/{step:03d}/result-identity.json'
    matches = []
    for row in source.entries:
        if row['path'] != path:
            continue
        if seal_ref is not None:
            identity = row['origin_identity']
            origin = source.snapshot.origins.get(identity_key(identity))
            if origin is None or origin.get('identity') != identity:
                raise ValueError('Historical dependency has no exact origin binding')
            if ('origin_identity' in seal_ref and seal_ref['origin_identity'] != identity
                    or seal_ref.get('path') not in {path, str(Path(origin['original_root']) / path)}
                    or 'size_bytes' in seal_ref and seal_ref['size_bytes'] != row['size_bytes']):
                continue
        matches.append(row)
    if seal_ref is None or 'origin_identity' not in seal_ref:
        same = [row for row in matches if row['origin_identity'] == source.origin_identity]
        if same:
            matches = same
    if len(matches) != 1:
        raise ValueError('Historical dependency has no unique exact original')
    return _snapshot_source(source.storage_root, source.snapshot, matches[0]['origin_identity'], step)


def source_for_ref(source, ref):
    identity = ref.get('origin_identity', source.origin_identity)
    if identity == source.origin_identity:
        return source
    if source.entries is None:
        return for_origin(source.storage_root, identity, step=source.step)
    return _snapshot_source(source.storage_root, source.snapshot, identity, source.step)


def at_step(source, step):
    if source.inherited:
        return _snapshot_source(source.storage_root, source.snapshot, source.origin_identity, step)
    return NodeSource(source.origin_identity, step, source.original_root, source.storage_root,
        accepted_head=source.accepted_head)


def _content_digest(path, *, context=None):
    """Read one explicitly selected retained control within its IO deadline."""
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            if context is not None:context.remaining_seconds()
            chunk = stream.read(1024 * 1024)
            if not chunk:break
            digest.update(chunk)
    return digest.hexdigest()


def _check_identity(path, ref, *, context=None, observed=None):
    """Compare a saved ordinary identity without upgrading legacy references."""
    saved = ref.get('file_stat')
    if saved is not None and (type(saved) is not list or len(saved) != 4
            or any(type(value) is not int for value in saved)
            or saved[2] != ref.get('size_bytes')):
        raise ValueError('Original file fingerprint is malformed')
    actual = files.stat_file(path, context=context)
    if 'size_bytes' in ref and actual['size_bytes'] != ref['size_bytes']:
        raise ValueError('Original size changed: ' + str(path))
    if saved is not None:
        _, inode, modified, _ = actual['source_stat']
        # A remount can renumber st_dev for the same exact original path.
        # Retain the saved schema while checking its inode, size and mtime.
        if saved[1:] != [inode, actual['size_bytes'], modified]:
            raise ValueError('Original file identity changed: ' + str(path))
    digest = ref.get('content_sha256')
    if digest is not None:
        if not _valid_content_sha256(digest):
            raise ValueError('Retained control content identity is malformed')
        if _content_digest(path, context=context) != digest:
            raise ValueError('Retained control content changed: ' + str(path))
        after = files.stat_file(path, context=context)
        if after != actual:
            raise ValueError('Retained control changed during verification: ' + str(path))
    if observed is not None:observed[path]=tuple(actual['source_stat'][:2])
    return path


def managed_material_parts(path):
    """Resolve either frozen managed-output view to its producer, call and name."""
    parts=PurePosixPath(path).parts
    if (len(parts)<7 or parts[:2]!=('inputs','parents') or not parts[2].isdecimal()
            or parts[2]!=f'{int(parts[2]):03d}'):
        return None
    if parts[3]=='experiments' and parts[5]=='outputs':
        return int(parts[2]),parts[4],'/'.join(parts[6:])
    if len(parts)>=8 and parts[3:5]==('artifacts','experiments') and parts[6]=='artifacts':
        return int(parts[2]),parts[5],'/'.join(parts[7:])
    return None


def _fork_input_owner(source, job, binding, field):
    """Follow only an unchanged declaration through the selected task chain."""
    seen = set()
    while job.get('fork_source') is not None:
        key = (identity_key(source.origin_identity), source.step)
        if key in seen:
            raise ValueError('Fork input has a cyclic task origin')
        seen.add(key)
        reference = job['fork_source']['job']
        parent = source_for_ref(source, reference)
        event, _, _ = task_acceptance(parent)
        proof = event['task_seal']['job']
        path = Path(reference['path'])
        logical = Path(parent.original_root)
        expected = Path(proof['path'])
        if ((path if path.is_absolute() else logical/path) != expected
                or 'size_bytes' in reference and reference['size_bytes'] != proof['size_bytes']):
            raise ValueError('Fork input changed its exact original task reference')
        parent_job = sealed_task_members(parent, event, names=('job',))['job']
        rows = [row for row in parent_job.get(field, []) if row['path'] == binding['path']]
        if len(rows) != 1 or rows[0] != binding:
            raise ValueError('Fork input differs from its exact original declaration')
        source, job = parent, parent_job
    return source


def _fork_global_input(source, job, binding, *, context=None):
    source = _fork_input_owner(source, job, binding, 'global_materials')
    selected = Path(binding['source'])
    actual = selected if selected.is_absolute() else Path(source.original_root)/selected
    return _check_identity(files.check_path(actual), binding, context=context)


def load_parent_display(task, job, ref, *, producer, context):
    """Return the selected display and, for a projection, its bound raw original."""
    from . import contracts as c
    step = int(PurePosixPath(ref['path']).parts[2])
    if producer is None:
        owner = (node_from_head(task.storage_root, step, head=task.accepted_head)
                 if task.accepted_head is not None else dependency(task, step))
        producer = dict(owner=owner)
    seal = producer.get('seal')
    if seal is None:
        seal = _json(source_record(producer['owner'], 'result-identity.json'))
    raw = producer.get('raw_path')
    if raw is None:
        raw = resolve_ref(producer['owner'], seal['raw_ref'], context=context)
    if 'payload' in producer and producer.get('raw_binding_sha256') == seal.get('raw_sha256'):
        original = producer['payload']
    else:
        evidence = {}
        original = c.read_scientific_source(raw, evidence=evidence)['payload']
        c._verify_raw_binding(seal, raw, raw_sha256=evidence['raw_sha256'])
    _, public = c._parent_public(job, ref, source=dict(payload=original))
    if public == original:
        return _check_identity(raw, ref, context=context), None
    publisher = _fork_input_owner(task, job, ref, 'direct_refs')
    projection = files.check_path(publisher.logical_workspace / relative(ref['path']))
    if c.regular(projection, limit=ref['size_bytes']).read_bytes() != c.json_bytes(public):
        raise ValueError('Selected public scientific projection changed')
    return _check_identity(projection, ref, context=context), (raw, seal['raw_ref'])


def _logical_input(root, path, *, source=None, context=None, verify_display=None):
    """Resolve one declared task path without requiring a host-side alias."""
    parts = PurePosixPath(path).parts
    if (len(parts)<5 or parts[:2]!=('project','nodes') or not parts[2].isdecimal()
            or parts[2]!=f'{int(parts[2]):03d}' or parts[3] not in {'inputs','work'}):
        return None
    step=int(parts[2]);root=Path(root)
    if source is None:
        from . import accepted_budget, contracts as c
        head = accepted_budget.read(root)
        if head.row(f'job/{step:03d}') is None:return None
        job=c.read_accepted_job(root, step, head=head)
    else:
        source=at_step(source,step)
        job=source_job(source)
    logical='/'.join(parts[3:])
    material_parts = PurePosixPath(logical).parts
    materials = []
    if (len(material_parts)>=5 and material_parts[:2]==('inputs','parents')
            and (material_parts[3]=='artifacts' or managed_material_parts(logical) is not None)):
        from . import handoff_state, material_references
        producers = {}
        handoff_state.load_material_sources(root,job['material_refs'],sources=producers,source=source)
        materials=[row for row in material_references.materials(job['material_refs'],sources=producers)
            if row['path']==logical]
    if materials:
        if any(row!=materials[0] for row in materials):raise ValueError('Logical input has conflicting originals')
        producer = producers[int(PurePosixPath(materials[0]['path']).parts[2])]
        original = bound_material_path(root,materials[0],source=producer['owner'],seal=producer['seal'])
        if verify_display is not None:
            verify_display(materials[0], original, sources=producers)
        return original
    rows=[row for row in [*job.get('global_materials',[]),*job.get('history',{}).get('inputs',[]),
        *job.get('history',{}).get('execution_recovery_materials',[])] if row['path']==logical]
    if rows:
        if any(row!=rows[0] for row in rows):raise ValueError('Logical input has conflicting originals')
        if 'source' not in rows[0]:raise ValueError('Legacy logical input original is unavailable')
        selected=Path(rows[0]['source'])
        if (source is not None and job.get('fork_source') is not None
                and rows[0] in job.get('global_materials', []) and not selected.is_absolute()
                and selected.parts[:2] == ('project', 'global')):
            relative(rows[0]['source'])
            return _fork_global_input(source, job, rows[0], context=context)
        if root/selected==root/path:
            # Frozen generated pages name their actual original, not an alias.
            # Only exact scientific membership permits this inherited read.
            entries=(source._index.get((identity_key(source.origin_identity),path),())
                if source is not None and source.inherited else ())
            if len(entries)!=1 or entries[0].get('visibility') not in {'scientific_input','historical_science'}:
                raise ValueError('Selected scientific input original is unavailable')
        if source is None:
            original = resolve_root_ref(root,rows[0],context=context)
            if verify_display is not None:
                history = job.get('history', {})
                framework = (rows[0] in history.get('inputs', []) and rows[0].get('kind') not in {'scientific_original', 'stopped_experiment_original'}
                             and rows[0] not in history.get('execution_recovery_materials', []))
                verify_display(rows[0], original, framework=framework)
            return original
        actual=selected if selected.is_absolute() else Path(source.original_root)/selected
        return _check_identity(files.check_path(actual),rows[0],context=context)
    direct=[row for row in job.get('direct_refs',[]) if row['path']==logical]
    if len(direct)==1:
        task = source if source is not None else node_from_head(root, step, head=head)
        original = load_parent_display(task, job, direct[0], producer=None, context=context)[0]
        if verify_display is not None:
            verify_display(direct[0], original, parent=True)
        return original
    return None


def _declared_science(source, actual, ref, *, context=None):
    """Resolve only a source explicitly named by this original task/declarations."""
    actual=Path(actual)
    if source.inherited and not source._index.get((identity_key(source.origin_identity),f'jobs/{source.step:03d}.json')):
        raise ValueError('Scientific path has no exact declared original membership')
    from . import handoff_state, material_references
    job=source_job(source)
    producers = {}
    handoff_state.load_material_sources(Path(source.original_root),job['material_refs'],sources=producers,source=source)
    materials = material_references.materials(job['material_refs'], sources=producers)
    rows=[*job.get('global_materials',[]),*materials,
        *job.get('history',{}).get('inputs',[]),
        *job.get('history',{}).get('execution_recovery_materials',[])]
    proofs=[]
    for row in rows:
        if 'source' not in row:continue
        path=Path(row['source'])
        if (path if path.is_absolute() else Path(source.original_root)/path)==actual:
            proofs.append(row)
    settings=source_settings(source)
    declaration=settings.get('source_provenance')
    if declaration is not None:
        document=_json(resolve_ref(source_for_ref(source,declaration),declaration,context=context))
        for row in document.get('declarations',[]):
            for name in ('origin','retained'):
                proof=row.get(name) or {}
                path=Path(proof.get('path',''))
                if (path if path.is_absolute() else Path(source.original_root)/path)==actual:
                    proofs.append(proof)
    if not proofs:
        raise ValueError('Scientific path has no exact declared original membership')
    if any(proof.get('size_bytes')!=proofs[0].get('size_bytes') for proof in proofs):
        raise ValueError('Scientific path has conflicting declared identities')
    for proof in proofs:
        _check_identity(files.check_path(actual),proof,context=context)
    return _check_identity(actual,ref,context=context)


def resolve_root_ref(root, ref, *, context=None, observed=None):
    if context is not None:context.remaining_seconds()
    if 'origin_identity' in ref:
        return resolve_ref(for_origin(root, ref['origin_identity']), ref, context=context)
    root = Path(root).absolute()
    reference_path = Path(ref.get('source', ref['path']))
    if reference_path.is_absolute():
        if not reference_path.is_relative_to(root):
            if 'source' not in ref and 'file_stat' not in ref:
                raise ValueError('External original requires an exact bound source')
            manifest=_manifest(root)
            if manifest is not None:
                origins=[row for row in manifest['origins'].values()
                    if reference_path.is_relative_to(row['original_root'])]
                if len(origins)==1:
                    owner=for_origin(root,origins[0]['identity'])
                    return resolve_ref(owner,ref,context=context)
                return _declared_science(selected_source(root),reference_path,ref,context=context)
            return _check_identity(files.check_path(reference_path), ref, context=context)
        path = relative(reference_path.relative_to(root).as_posix())
    else:
        path = relative(str(reference_path))
    actual = root / path
    parts = PurePosixPath(path).parts
    parent_display = (len(parts) == 7 and parts[3:5] == ('inputs', 'parents')
                      and parts[5].isdecimal() and parts[6] == 'conclusion.json')
    if parts[:2] == ('project', 'nodes') and (sys.platform == 'darwin' or parent_display):
        # Select through the job even if a registered link was removed or
        # replaced with an ordinary file of the same size.
        if (len(parts) >= 5 and parts[2].isdecimal() and parts[2] == f'{int(parts[2]):03d}'
                and parts[3] in {'inputs', 'work'}):
            from . import mac_input_view, shared_input_views
            work = root.joinpath(*parts[:3])
            if shared_input_views.wake_output(work, actual):
                from . import accepted_budget, contracts as c
                step = int(parts[2])
                head = accepted_budget.read(root)
                task = node_from_head(root, step, head=head)
                if task.inherited:
                    return resolve_ref(task, dict(ref, path=path), context=context)
                base = head.base
                job = c.read_accepted_job(root, step, head=head)
                policy = dict(base=base, head=head, policy=c.settings_for_job(root, job, base=base, head=head))
                bound = mac_input_view.load_wake_originals(root, job, input_policy=policy).get(actual)
                if bound is None:
                    raise ValueError('Unselected wake output')
                mac_input_view.verify_material(root, work, actual, bound, preparing=True)
                return _check_identity(bound, ref, context=context, observed=observed)
            if parts[3] == 'inputs' and (parent_display or mac_input_view.registered(root, work)):
                # The display can be projected, compiled or omitted. Check its
                # registration with the same producer facts as the original.
                verify = (mac_input_view.input_display_check(root, work, preparing_author=True)
                          if sys.platform == 'darwin' else None)
                bound = _logical_input(root, path, context=context, verify_display=verify)
                if bound is not None:
                    if verify is None:
                        shared_input_views._exact(actual)
                    return _check_identity(bound, ref, context=context, observed=observed)
    if not actual.exists():
        bound=_logical_input(root,path,context=context)
        if bound is not None:return _check_identity(bound,ref,context=context,observed=observed)
    if actual.exists() or _manifest(root) is None:
        return _check_identity(actual, ref, context=context, observed=observed)
    step = None
    if len(parts) >= 2 and parts[0] in {'native-evidence', 'jobs'}:
        candidate = parts[1].split('.')[0]
        if candidate.isdecimal():step = int(candidate)
    elif len(parts) >= 3 and parts[:2] == ('project', 'nodes') and parts[2].isdecimal():
        step = int(parts[2])
    if step is not None:
        return resolve_ref(node(root, step), dict(ref, path=path), context=context)
    manifest = _manifest(root)
    matches = [row for row in manifest['entries'] if row['path'] == path
        and all(field not in ref or row.get(field) == ref[field] for field in ('size_bytes',))]
    if len(matches) != 1:
        raise ValueError('Original reference requires an explicit origin identity')
    return resolve_ref(for_origin(root, matches[0]['origin_identity']), dict(matches[0],
        **{key: ref[key] for key in ('file_stat',) if key in ref}), context=context)


def material_path(root, material):
    """Resolve the actual bound source and verify its producer's saved identity."""
    root = Path(root).absolute()
    saved = material
    parts = PurePosixPath(material.get('path', '')).parts
    managed=managed_material_parts(material.get('path',''))
    if ('file_stat' not in material and len(parts) >= 5
            and parts[:2] == ('inputs', 'parents') and parts[2].isdecimal()
            and parts[2] == f'{int(parts[2]):03d}' and (parts[3] == 'artifacts' or managed is not None)):
        owner = node(root, int(parts[2]))
        seal_path = owner.storage_root / f'native-evidence/{owner.step:03d}/result-identity.json'
        if owner.inherited or seal_path.exists():
            seal = _json(source_record(owner, 'result-identity.json'))
            matches = [row for row in seal.get('materials', [])
                if {key: value for key, value in row.items() if key != 'file_stat'} == material]
            if len(matches) != 1:
                raise ValueError('Scientific material differs from its exact producer seal')
            saved = matches[0]
        else:
            local=PurePosixPath(*parts[4:])
            own=owner.logical_workspace/(str(local) if local.parts[0]=='experiments' else 'artifacts/'+str(local))
            if parts[3]=='experiments' or Path(material['source'])!=own:
                # A stopped managed writer already saved this exact output in
                # the existing same-call observation before the node seal.
                if managed is None:
                    raise ValueError('Unsealed material has no exact current producer original')
                from . import experiment_client, experiments
                _,call,name=managed
                if not experiments.ID.fullmatch(call):raise ValueError('Unsealed managed material call changed')
                observation=_json(experiment_client.record_directory(root,owner.step)/'calls'/call/'execution-observation.json')
                experiments.verify_observation(observation,lambda proof:Path(proof['path']),
                    interface=observation['interface'],verify_files=False)
                matches=[item for item in observation.get('scientific_outputs',observation['outputs'])
                    if item['name']==name and item['path']==material['source']
                    and item['size_bytes']==material['size_bytes']]
                if len(matches)!=1:raise ValueError('Unsealed managed material differs from its saved original')
                saved=dict(material,**{key:matches[0][key] for key in ('file_stat',) if key in matches[0]})
    return _material_path(root, saved)


def bound_material_path(root, material, *, source, seal, observed=None):
    """Consume an owner's exact producer seal without reopening that seal."""
    public = {key: value for key, value in material.items() if key != 'file_stat'}
    matches = [row for row in seal.get('materials', [])
        if {key: value for key, value in row.items() if key != 'file_stat'} == public]
    if len(matches) != 1:
        raise ValueError('Scientific material differs from its exact producer seal')
    if source.step != int(PurePosixPath(public['path']).parts[2]):
        raise ValueError('Scientific material belongs to another producer')
    return _material_path(Path(root).absolute(), matches[0],observed=observed)


def _material_path(root, saved, *, observed=None):
    source = Path(saved['source'])
    parts = PurePosixPath(saved.get('path', '')).parts
    ref = dict(path=str(source), **{field: saved[field]
        for field in ('size_bytes', 'file_stat') if field in saved})
    if not source.is_absolute() or source.is_relative_to(root):
        return resolve_root_ref(root, ref, observed=observed)
    manifest = _manifest(root)
    if manifest is None:
        return _check_identity(files.check_path(source), ref)
    matches = []
    for origin in manifest['origins'].values():
        logical = Path(origin['original_root'])
        if source.is_relative_to(logical):
            relative_path = source.relative_to(logical).as_posix()
            matches.append((origin,relative_path))
    if not matches:
        return _declared_science(selected_source(root),source,ref)
    if len(matches) != 1:
        raise ValueError('Scientific material has no unique exact inherited origin')
    origin,path=matches[0]
    owner_step=int(parts[2]) if len(parts)>=3 and parts[:2]==('inputs','parents') and parts[2].isdecimal() else 1
    return resolve_ref(for_origin(root, origin['identity'],step=owner_step),dict(ref,path=path))


def material_owner(source, material, *, allow_external=False):
    """Return the exact bound owner and relative name, or None for an external locator when allowed."""
    logical = Path(material['source'])
    if not logical.is_absolute():
        return source, relative(material['source'])
    own_root = Path(source.original_root)
    if logical.is_relative_to(own_root):
        return source, logical.relative_to(own_root).as_posix()
    if source.snapshot is not None:
        origins = source.snapshot.origins
    else:
        root = source.storage_root.parents[1] if source.inherited else source.storage_root
        manifest = _manifest(root)
        if manifest is None:
            if allow_external:
                return None
            raise ValueError('Material is outside its original instance')
        origins = manifest['origins']
    matches = []
    for origin in origins.values():
        logical_root = Path(origin['original_root'])
        if logical.is_relative_to(logical_root):
            path = logical.relative_to(logical_root).as_posix()
            matches.append((origin,path))
    if not matches and allow_external:
        return None
    if len(matches) != 1:
        raise ValueError('Material has no unique exact original origin')
    origin,path=matches[0]
    if source.snapshot is not None:
        return _snapshot_source(source.storage_root, source.snapshot, origin['identity'], source.step), path
    return _source(root, manifest, origin['identity'], source.step), path


def has_original(source, path):
    """Host-side existence in retained storage, independent of science indexing.

    This checks current retained presence; it does not attest historical absence
    or add a private original to a task's scientific input bindings.
    """
    path = relative(path)
    if source.inherited:
        if not source._index.get((identity_key(source.origin_identity), path)):
            try:
                resolve_ref(source,dict(path=path))
            except (OSError,ValueError):
                return False
            return True
    elif not (source.storage_root / path).exists():
        return False
    resolve_ref(source, dict(path=path))
    return True


def resolve_ref(source, ref, *, context=None):
    from . import handoff_state
    if handoff_state.loading_sealed():
        return sealed_path(source, ref)
    if context is not None: context.remaining_seconds()
    if not isinstance(source, NodeSource) or not isinstance(ref, dict):
        raise ValueError('Exact original handle and reference required')
    origin = ref.get('origin_identity', source.origin_identity)
    key = identity_key(origin)
    raw_path = ref.get('source', ref['path'])
    if origin != source.origin_identity:
        raise ValueError('Cross-origin reference requires its own original handle')
    if Path(raw_path).is_absolute() and not Path(raw_path).is_relative_to(Path(source.original_root)):
        if source.inherited:
            return _declared_science(source,Path(raw_path),ref,context=context)
        if 'file_stat' in ref:
            return _check_identity(files.check_path(Path(raw_path)), ref, context=context)
        return _declared_science(source,Path(raw_path),ref,context=context)
    if Path(raw_path).is_absolute():
        original = Path(raw_path)
        if not original.is_relative_to(Path(source.original_root)):
            raise ValueError('Original reference escaped its declared origin')
        path = relative(original.relative_to(source.original_root).as_posix())
    else:
        path = relative(raw_path)
    expected = ref
    if source.entries is None:
        actual = files.check_path(source.storage_root / path)
        if not actual.exists():
            bound=_logical_input(source.storage_root,path,source=source,context=context)
            if bound is not None:actual=bound
    else:
        matches = source._index.get((key, path), ())
        if len(matches) != 1:
            bound=_logical_input(Path(source.original_root),path,source=source,context=context)
            if bound is not None:return _check_identity(bound,ref,context=context)
            return _declared_science(source,Path(source.original_root)/path,ref,context=context)
        entry = matches[0]
        if entry['storage_path'] != f'inherited/{key}/{path}':
            raise ValueError('Original storage binding changed')
        if 'size_bytes' in ref and ref['size_bytes'] != entry['size_bytes']:
            raise ValueError('Original reference differs from its frozen binding')
        expected = entry
        if entry.get('visibility') in {'scientific_input','historical_science'}:
            bound=_logical_input(Path(source.original_root),path,source=source,context=context)
            actual=(files.check_path(Path(source.original_root)/path) if bound is None else bound)
        else:
            actual = files.check_path(source.storage_root / entry['storage_path'])
            # A copied control's source fingerprint is not the identity of its
            # child inode. Its bounded immutable entry binds the transported
            # control; scientific references still check their real originals.
    _check_identity(actual, expected, context=context)
    if expected is not ref and 'file_stat' in ref and entry.get('visibility') in {'scientific_input','historical_science'}:
        _check_identity(actual, ref, context=context)
    return actual

def copied_control(root, path, *, context=None):
    """Recover the origin of a previously resolved host control in this fork."""
    root = files.check_path(Path(root).absolute())
    raw = Path(path)
    if '..' in raw.parts:
        raise ValueError('Copied control path cannot contain parent traversal')
    path = raw.absolute()
    base = root / FORK_DIRECTORY / 'inherited'
    if not path.is_relative_to(base):
        return None
    parts = path.relative_to(base).parts
    manifest = _manifest(root)
    if len(parts) < 2 or manifest is None or parts[0] not in manifest['origins']:
        raise ValueError('Copied control has no exact fork origin')
    key, logical = parts[0], Path(*parts[1:]).as_posix()
    source = _source(root, manifest, manifest['origins'][key]['identity'], 1)
    entries = source._index.get((key, logical), ())
    if (len(entries) != 1 or entries[0]['visibility'] != 'host_proof'
            or resolve_ref(source, dict(path=logical), context=context) != path):
        raise ValueError('Copied control lost its original storage binding')
    return source, Path(source.original_root) / logical


def sealed_path(source, ref):
    """Locate an accepted sealed binding without reopening its verification."""
    raw = Path(ref.get('source', ref['path']))
    own = Path(source.original_root)
    if raw.is_absolute() and not raw.is_relative_to(own):
        return raw
    path = relative(raw.relative_to(own).as_posix() if raw.is_absolute() else str(raw))
    if source.entries is None:
        return source.storage_root / path
    entries = source._index.get((identity_key(source.origin_identity), path), ())
    if len(entries) != 1:
        return own / path
    entry = entries[0]
    return (own / path if entry.get('visibility') in {'scientific_input', 'historical_science'}
        else source.storage_root / entry['storage_path'])


def original_ref(source, path):
    path = relative(path)
    actual = resolve_ref(source, dict(path=path))
    proof = files.stat_file(actual)
    return dict(origin_identity=source.origin_identity, path=path,
        size_bytes=proof['size_bytes'])


def _task_control_bytes(source, path):
    """Acquire one retained host control, preserving its transported digest."""
    path = relative(path)
    entry = None
    if source.inherited:
        key = identity_key(source.origin_identity)
        matches = source._index.get((key, path), ())
        if len(matches) != 1:
            raise ValueError('Accepted task control has no exact retained original')
        entry = matches[0]
        if (entry.get('visibility') != 'host_proof'
                or entry.get('storage_path') != f'inherited/{key}/{path}'
                or not _valid_content_sha256(entry.get('content_sha256'))):
            raise ValueError('Accepted task control lost its retained content identity')
        actual = files.check_path(source.storage_root / entry['storage_path'])
    else:
        actual = files.check_path(source.storage_root / path)
    before = files.stat_file(actual)
    if before['size_bytes'] > 32 * 1024 * 1024:
        raise ValueError('Original control JSON exceeds its finite parse bound')
    payload = actual.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    if files.stat_file(actual) != before:
        raise ValueError('Accepted task control changed during verification')
    if entry is not None and (len(payload) != entry['size_bytes']
            or digest != entry['content_sha256']):
        raise ValueError('Retained control content changed: ' + str(actual))
    return payload, digest


def task_acceptance(source):
    """Acquire a task's exact accepted event without reopening ancestor ledgers."""
    from . import accepted_budget, contracts as c
    slot = f'job/{source.step:03d}'
    head_row = None
    if source.inherited:
        entries = source._index.get((identity_key(source.origin_identity),
            f'jobs/{source.step:03d}.json'), ())
        if len(entries) != 1:
            raise ValueError('Accepted task has no unique retained job binding')
        event_ref = entries[0].get('job_accept_ref')
        logical_root = Path(source.original_root)
        settings_ref = source.origin_identity['settings_ref']
    else:
        head = source.accepted_head
        if head is None:
            head = accepted_budget.read(source.storage_root)
        head_row = head.row(slot)
        event_ref = None if head_row is None else head_row.get('job_accept_ref')
        logical_root = Path(head['logical_root'])
        settings_ref = head['settings_ref']
    if (not isinstance(event_ref, dict) or set(event_ref) != {'path'}
            or not isinstance(event_ref['path'], str)):
        raise ValueError('Accepted scientific task requires its exact job_accept reference')
    event_path = Path(event_ref['path'])
    if not event_path.is_absolute() or not event_path.is_relative_to(logical_root):
        raise ValueError('Accepted task event escaped its original instance')
    relative_path = relative(event_path.relative_to(logical_root).as_posix())
    payload, digest = _task_control_bytes(source, relative_path)
    event = json.loads(payload)
    if (not isinstance(event, dict) or not isinstance(event.get('index_updates'), dict)
            or not isinstance(event.get('head_updates'), dict)):
        raise ValueError('Accepted task event lost its accepted checkpoint')
    seq = event.get('seq')
    if (type(seq) is not int or seq < 1
            or head_row is not None and seq > head['seq']
            or event_ref != dict(path=str(logical_root/'control-ledger'/f'{seq:06d}.json'))
            or event.get('kind') != 'job_accept' or type(event.get('step')) is not int
            or event['step'] != source.step
            or event.get('settings_ref') != settings_ref
            or settings_ref != dict(path=str(logical_root/'settings.json'))
            or event.get('job_accept_ref') != event_ref):
        raise ValueError('Accepted task event changed its exact identity')
    paths = c.task_paths(logical_root, source.step)
    seal = event.get('task_seal')
    if not isinstance(seal, dict) or set(seal) != set(paths):
        raise ValueError('Accepted scientific task requires its complete task seal')
    for name, path in paths.items():
        proof = seal[name]
        if (not isinstance(proof, dict)
                or set(proof) != {'path', 'size_bytes', 'content_sha256'}
                or proof['path'] != str(path)
                or type(proof['size_bytes']) is not int or proof['size_bytes'] < 0
                or not _valid_content_sha256(proof['content_sha256'])):
            raise ValueError('Accepted task seal changed its exact member')
    change = event.get('index_updates', {}).get(slot)
    row = change.get('current') if isinstance(change, dict) else None
    expected_job_ref = dict(path=str(paths['job']))
    if (not isinstance(row, dict) or type(row.get('step')) is not int
            or row['step'] != source.step
            or not isinstance(row.get('role'), str)
            or row.get('job_ref') != expected_job_ref
            or row.get('task_seal') != seal or row.get('job_accept_ref') != event_ref
            or event.get('job_ref') != expected_job_ref
            or event.get('head_updates', {}).get('current_job') != row):
        raise ValueError('Accepted task event lost its exact accepted job slot')
    if head_row is not None and any(head_row.get(name) != row.get(name)
            for name in ('step', 'role', 'job_ref', 'task_seal', 'job_accept_ref')):
        raise ValueError('Accepted task event differs from its accepted observation')
    return event, dict(event_ref), digest


def sealed_task_members(source, event, *, names=('job', 'science_task', 'result_schema')):
    """Acquire requested members against an owner's already accepted event."""
    from . import contracts as c
    logical_root = Path(event['settings_ref']['path']).parent
    paths = c.task_paths(logical_root, source.step)
    values = {}
    for name in names:
        if name not in paths:
            raise ValueError('Unknown accepted scientific task member')
        proof = event['task_seal'][name]
        if proof['path'] != str(paths[name]):
            raise ValueError('Accepted task seal changed its exact member path')
        payload, digest = _task_control_bytes(source, paths[name].relative_to(logical_root).as_posix())
        if len(payload) != proof['size_bytes'] or digest != proof['content_sha256']:
            raise ValueError('Accepted scientific task seal changed')
        values[name] = json.loads(payload)
    if 'job' in values:
        row = event['index_updates'][f'job/{source.step:03d}']['current']
        if (type(values['job'].get('step')) is not int
                or values['job']['step'] != source.step or values['job'].get('role') != row['role']):
            raise ValueError('Original job changed its logical identity')
    return values


def source_job(source):
    if not source.inherited:
        from . import accepted_budget, contracts as c
        head = source.accepted_head
        if head is None:
            head = accepted_budget.read(source.storage_root)
        return c.read_accepted_job(source.storage_root, source.step, head=head)
    event, _, _ = task_acceptance(source)
    return sealed_task_members(source, event, names=('job',))['job']


def accepted_candidate_rows(rows, updates):
    """Fold scientific events by exact candidate origin before raw keys collide."""
    from . import accepted_search, candidate_refs
    for name, change in updates.items():
        if not name.startswith('search/'):
            continue
        row = change['current']
        if name.startswith('search/candidate/'):
            canonical = candidate_refs.origin_candidate(row['origin_identity'], row['observation']['id'])
            name = accepted_search.key('candidate', canonical)
        rows[name] = row


def candidate_mapping_from_rows(rows, *, origin=None):
    """Reproduce only the accepted candidate identity projection, without IO."""
    from . import candidate_refs
    mapping = {}
    for name, row in rows.items():
        if name.startswith('search/candidate/'):
            raw = row['observation']['id']
            canonical = candidate_refs.origin_candidate(row['origin_identity'], raw)
            mapping[canonical] = canonical
            if origin is None or row['origin_identity'] == origin:
                raw = candidate_refs.original_id(row['origin_identity'], raw)
                if raw in mapping and mapping[raw] != canonical:
                    raise ValueError('Candidate projection has ambiguous original instance identity')
                mapping[raw] = canonical
    return mapping


def validate_history_projection(parent_history, child_history, *, mapping,
        parent_snapshot, child_snapshot, child_identity, host_prefix, host_snapshot_ref,
        formal_review=False):
    """Validate one fork's complete history projection from already acquired facts."""
    import copy
    from . import accepted_prefix
    identity_key(child_identity)
    prefix = copy.deepcopy(parent_history.get('prefix'))
    if not isinstance(prefix, dict):
        raise ValueError('Fork history lost its accepted scientific prefix')
    prefix['branch'] = child_identity
    prefix['visibility_root'] = dict(path=accepted_prefix.PUBLIC+'/'+child_identity['goal_id'])
    if host_prefix != prefix:
        raise ValueError('Fork history changed its accepted host prefix projection')
    expected_snapshot = copy.deepcopy(parent_snapshot)
    if not isinstance(expected_snapshot, dict) or not isinstance(child_snapshot, dict):
        raise ValueError('Fork history lost its exact accepted breadth snapshot')
    for field in ('current_candidate', 'a_recommended', 'historical_a_recommendation', 'actual_submission'):
        item = expected_snapshot.get(field)
        if isinstance(item, dict) and item.get('candidate_id') is not None:
            item['candidate_id'] = mapping.get(item['candidate_id'], item['candidate_id'])
    if child_snapshot != expected_snapshot:
        raise ValueError('Fork breadth snapshot differs from its deterministic candidate projection')
    expected_history = copy.deepcopy(parent_history)
    if not formal_review:
        expected_history['prefix'] = host_prefix
        expected_history['breadth_snapshot'] = host_snapshot_ref
    if child_history != expected_history:
        raise ValueError('Frozen history differs from its exact original task projection')


def source_settings(source):
    job = source_job(source)
    return source_settings_for_job(source, job=job)


def source_settings_for_job(source, *, job):
    """Consume the source owner's already acquired frozen task."""
    from . import accepted_budget, configuration_updates
    if source.entries is None:
        head = source.accepted_head
        if head is None:
            head = accepted_budget.read(source.storage_root)
        return configuration_updates.policy_for_job(source.storage_root, job, base=head.base, head=head)
    initial = _json(resolve_ref(source, dict(path='settings.json')))
    if initial.get('goal_id') != source.origin_identity['goal_id']:
        raise ValueError('Original settings lost its instance identity')
    revision = job.get('configuration_revision')
    if revision is None: return initial
    number = revision['revision']
    predecessor = dict(path='settings.json')
    selected = None
    for index in range(1, number + 1):
        relative_path = f'host-control/configuration/revisions/{index:06d}.json'
        current = _json(resolve_ref(source, dict(path=relative_path)))
        identity = _json(resolve_ref(source, dict(path=f'host-control/configuration/identities/{index:06d}.json')))
        expected = dict(path=str(Path(source.original_root) / relative_path))
        if identity != expected or current.get('revision') != index or current.get('predecessor') != predecessor:
            raise ValueError('Original configuration predecessor changed')
        predecessor = dict(path=relative_path)
        selected = current['settings']
    if revision != dict(revision=number, **predecessor):
        raise ValueError('Original job configuration binding changed')
    return selected

def source_record(source, name):
    name = relative(name)
    if '/' in name:
        raise ValueError('Native original name must be one declared member')
    record = (f'native-evidence/{source.step:03d}' if name in {
        'result-identity.json', 'result.json', 'native-authorship.json', 'input-provenance.json',
        'provenance.json', 'observation.json', 'formal-review.json'} else source.native_record)
    if record is None:
        if source.entries is None:
            from . import execution
            record = execution.record(source.storage_root, source.step).relative_to(source.storage_root).as_posix()
        else:
            record = f'native-evidence/{source.step:03d}'
    return resolve_ref(source, dict(path=record + '/' + name))


def source_raw(source):
    return source_record(source, 'science-output.json')


def source_sequence(root, before_step, *, source_cutoff=None, extra_steps=()):
    if type(before_step) is not int or before_step < 1:
        raise ValueError('Exact history boundary required')
    root = files.check_path(Path(root).absolute())
    from . import accepted_budget
    head = accepted_budget.read(root)
    manifest = _manifest(root)
    inherited = [] if manifest is None else manifest['prefix_entries']
    steps = {row['step'] for row in inherited if row['step'] < before_step}
    local_steps = set(head.job_steps())
    for step in local_steps:
        if step < before_step:
            if (root / 'native-evidence' / f'{step:03d}' / 'result-identity.json').exists():
                steps.add(step)
    if source_cutoff is not None:
        if (type(source_cutoff) is not int or not 0 <= source_cutoff < before_step
                or list(extra_steps) != sorted(set(extra_steps))
                or any(type(step) is not int or not source_cutoff < step < before_step for step in extra_steps)):
            raise ValueError('Invalid exact scientific cutoff')
        steps = {step for step in steps if step <= source_cutoff} | set(extra_steps)
    elif extra_steps:
        raise ValueError('Extra nodes require an exact cutoff')
    snapshot = _source_snapshot(root,manifest) if manifest is not None else None
    inherited_by_step = {row['step']: row for row in inherited}
    identity = None
    result = []
    for step in sorted(steps):
        if step in local_steps:
            if identity is None:
                identity = dict(goal_id=head.base['goal_id'],
                    settings_ref=dict(path=str(root / 'settings.json')))
            result.append(NodeSource(identity, step, str(root), root, accepted_head=head))
        else:
            row = inherited_by_step.get(step)
            if row is None:
                raise ValueError('Exact scientific sequence member is missing')
            result.append(_source(root, manifest, row['origin_identity'], step, snapshot=snapshot))
    return result


def history_source(source, job):
    """Acquire each accepted hop, then validate its declared history projection."""
    if job.get('fork_source') is None:
        return source
    event, _, _ = task_acceptance(source)
    owner = sealed_task_members(source, event)['job']
    return history_source_from_task(source, job, event=event, frozen_job=owner)


def history_source_from_task(source, job, *, event, frozen_job):
    """Validate history from the task owner's already verified accepted originals."""
    owner = frozen_job
    if (owner.get('history', {}) != job.get('history', {})
            or owner.get('fork_source') != job.get('fork_source')):
        raise ValueError('Frozen history differs from its exact accepted task')
    seen = {(identity_key(source.origin_identity), source.step)}
    while owner.get('fork_source') is not None:
        ref = owner['fork_source']['job']
        parent = source_for_ref(source, ref)
        key = (identity_key(parent.origin_identity), parent.step)
        if key in seen:
            raise ValueError('Frozen history has a cyclic task origin')
        seen.add(key)
        parent_event, _, _ = task_acceptance(parent)
        parent_job = sealed_task_members(parent, parent_event)['job']
        if parent_job.get('engineering_repair') != owner.get('engineering_repair'):
            raise ValueError('Fork repair differs from its exact original task')
        manifest = json.loads(_task_control_bytes(source, MANIFEST)[0])
        if (not isinstance(manifest, dict) or manifest.get('version') != 2
                or manifest.get('kind') != 'scientific_fork'
                or manifest.get('source', {}).get('origin_identity') != parent.origin_identity
                or manifest['source'].get('step') != parent.step
                or manifest['source'].get('job_ref') != ref
                or manifest.get('cut', {}).get('history') != parent_job.get('history', {})):
            raise ValueError('Fork history lost its exact per-hop source manifest')
        parent_history = parent_job.get('history', {})
        entries = manifest.get('prefix_entries')
        prefix = parent_history.get('prefix', {})
        if (not isinstance(entries, list) or type(prefix.get('count')) is not int
                or len(entries) != prefix['count']):
            raise ValueError('Fork history lost its accepted candidate mapping evidence')
        rows = {}
        members = set()
        for entry in entries:
            member_key = (identity_key(entry['origin_identity']), entry['step'])
            if member_key in members:
                raise ValueError('Fork history repeats an accepted scientific member')
            members.add(member_key)
            scientific_ref = entry['scientific_event']
            scientific_owner = source_for_ref(source, scientific_ref)
            scientific = _json(resolve_ref(scientific_owner, scientific_ref))
            if (scientific.get('kind') != 'scientific_seal'
                    or scientific.get('step') != entry['step']
                    or not isinstance(scientific.get('index_updates'), dict)):
                raise ValueError('Fork history lost its exact accepted scientific event')
            accepted_candidate_rows(rows, scientific['index_updates'])
        row = event['index_updates'][f'job/{source.step:03d}']['current']
        parent_snapshot_ref = parent_history.get('breadth_snapshot')
        child_snapshot_ref = row.get('input_search_ref')
        if not isinstance(parent_snapshot_ref, dict) or not isinstance(child_snapshot_ref, dict):
            raise ValueError('Fork history lost its frozen breadth snapshot reference')
        parent_snapshot = _json(resolve_ref(source_for_ref(parent, parent_snapshot_ref), parent_snapshot_ref))
        child_snapshot = _json(resolve_ref(source_for_ref(source, child_snapshot_ref), child_snapshot_ref))
        validate_history_projection(parent_history, owner.get('history', {}),
            mapping=candidate_mapping_from_rows(rows,
                origin=parent_snapshot_ref.get('origin_identity', parent.origin_identity)), parent_snapshot=parent_snapshot,
            child_snapshot=child_snapshot, child_identity=source.origin_identity,
            host_prefix=row.get('prefix'), host_snapshot_ref=child_snapshot_ref,
            formal_review=parent_job.get('formal_review') is not None)
        source, owner, event = parent, parent_job, parent_event
    return source


def recovery_refs(source, job):
    refs=job.get('history',{}).get('execution_recoveries',[])
    # This legacy list does not own modern accepted-search recovery bindings.
    if not refs:return []
    owner=history_source(source,job)
    return ([dict(ref,origin_identity=ref.get('origin_identity',owner.origin_identity)) for ref in refs]
        if owner.inherited else refs)


def frozen_recovery_refs(root, before_step):
    from . import accepted_budget
    head = accepted_budget.read(root)
    manifest = _manifest(root)
    rows = [] if manifest is None else list(manifest['cut'].get('execution_recoveries', []))
    for step in head.job_steps():
        if step < before_step:
            source = node_from_head(root, step, head=head)
            for value in recovery_refs(source, source_job(source)):
                if value not in rows:
                    rows.append(value)
    return rows
