"""Mutable pending user advice, frozen once at an exact new scientific task."""
from contextlib import contextmanager
from pathlib import Path
import uuid

from . import budget, contracts


def _path(root, guidance_id):
    if not isinstance(guidance_id, str) or len(guidance_id) != 32 or any(c not in '0123456789abcdef' for c in guidance_id):
        raise ValueError('Exact guidance ID required')
    return Path(root) / 'host-control' / 'guidance' / f'{guidance_id}.json'


def _validate(text, target, kind, effective_step, scope):
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Nonempty user guidance required')
    if scope not in {'next', 'research'}:
        raise ValueError('Guidance scope must be next or research')
    if target not in {'global', 'H', 'W', 'A', 'E'} or kind not in {'advice', 'goal_change'}:
        raise ValueError('Guidance requires an explicit supported target and type')
    if effective_step is not None and (type(effective_step) is not int or effective_step < 1):
        raise ValueError('Effective step must be a positive exact node number')
    if kind == 'goal_change' and (effective_step is None or target != 'global'):
        raise ValueError('A goal change requires an explicit effective step and global target')


def list_guidance(root):
    root = Path(root).resolve()
    with budget._ledger_writer(root):
        values = [contracts.read(contracts.regular(path)) for path in sorted((root / 'host-control' / 'guidance').glob('*.json'))]
        for value in values:
            path = root / 'host-control' / 'guidance-revocations' / f"{value['guidance_id']}.json"
            if path.exists():
                value['future_revocation'] = contracts.read(contracts.regular(path))
        return sorted(values, key=lambda row: row.get('sequence', 0))


def submit(root, text, *, target='global', kind='advice', effective_step=None, scope='next'):
    root = Path(root).resolve()
    if kind == 'goal_change':
        scope = 'research'
    _validate(text, target, kind, effective_step, scope)
    value = dict(guidance_id=uuid.uuid4().hex, revision=1, status='pending', text=text.strip(),
                 target=target, kind=kind, effective_step=effective_step, scope=scope)
    with budget._ledger_writer(root):
        value['sequence'] = 1 + len(list((root / 'host-control' / 'guidance').glob('*.json')))
        contracts.write(_path(root, value['guidance_id']), value)
        from . import turn_input
        value = turn_input.offer(root, value)
    return value


def _pending(root, guidance_id, expected_revision):
    value = contracts.read(contracts.regular(_path(root, guidance_id)))
    if type(expected_revision) is not int or value['revision'] != expected_revision:
        raise ValueError('Pending guidance revision changed; read the current revision first')
    if value['status'] != 'pending':
        raise ValueError('Applied or revoked guidance is immutable')
    if value.get('turn_input'):
        raise ValueError('Guidance is already bound to an exact running native turn')
    return value


def edit(root, guidance_id, text, *, expected_revision):
    root = Path(root).resolve()
    with budget._ledger_writer(root) as base:
        _settle_accepted(root, base=base, current={})
        value = _pending(root, guidance_id, expected_revision)
        _validate(text, value['target'], value['kind'], value['effective_step'], value['scope'])
        value.update(text=text.strip(), revision=value['revision'] + 1)
        contracts.write(_path(root, guidance_id), value)
    return value


def revoke(root, guidance_id, *, expected_revision):
    root = Path(root).resolve()
    with budget._ledger_writer(root) as base:
        head, _ = _settle_accepted(root, base=base, current={})
        value = contracts.read(contracts.regular(_path(root, guidance_id)))
        if type(expected_revision) is not int or value['revision'] != expected_revision:
            raise ValueError('Guidance revision changed')
        if value['status'] == 'applied' and value.get('scope') == 'research':
            path = root / 'host-control' / 'guidance-revocations' / f'{guidance_id}.json'
            if path.exists():
                return contracts.read(contracts.regular(path))
            receipt = dict(guidance_id=guidance_id, revision=expected_revision, status='revoked',
                           revocation_id=uuid.uuid4().hex,
                           effective_step=1 + head['max_local_step'])
            contracts.write(path, receipt)
            return receipt
        value = _pending(root, guidance_id, expected_revision)
        value.update(status='revoked', revision=value['revision'] + 1)
        contracts.write(_path(root, guidance_id), value)
    return value


@contextmanager
def binding(root, step, role, retained):
    """Independent binding entry, with one original-settings observation."""
    with binding_from_base(root, step, role, retained,
            base=contracts.settings(root)) as (values, _):
        yield values


def load_binding_facts(root, *, retained):
    """Produce current originals once while the binding owner holds its lock."""
    inherited = _inherited_binding(root, retained) if retained is not None else {}
    return load_binding_facts_from_inherited(root, retained=retained, inherited=inherited)


def load_binding_facts_from_inherited(root, *, retained, inherited):
    """Read current local guidance using the caller's verified inherited bindings."""
    root = Path(root)
    paths = (sorted((root / 'host-control' / 'guidance').glob('*.json'))
        if retained is None else [_path(root, identity) for identity in
            dict.fromkeys(row['guidance_id'] for row in retained.get('user_guidance', []))
            if identity not in inherited])
    current, revocations = dict(inherited), {}
    for path in paths:
        value = contracts.read(contracts.regular(path))
        identity = value['guidance_id']
        current[identity] = value
        revoked = root / 'host-control' / 'guidance-revocations' / f'{identity}.json'
        if revoked.exists():
            revocations[identity] = contracts.read(contracts.regular(revoked))
    return current, revocations


def _inherited_binding(root, job):
    if not job.get('fork_source'):
        return {}
    from . import fork_sources
    return inherited_binding_from_selected(job, fork_sources.selected_task(root))


def inherited_binding_from_selected(job, selected):
    identity = dict(job=selected['source_job_ref'], task=selected['source_task_ref'])
    values = selected['job'].get('user_guidance', [])
    if (job['fork_source'] != identity
            or job.get('user_guidance', [])[:len(values)] != values):
        raise ValueError('Fork advice changed its exact inherited original')
    return {value['guidance_id']: value for value in values}


def select_binding(step, role, retained, *, current, revocations):
    """Select frozen statements from already produced guidance originals."""
    values = []
    if retained is not None:
        values = list(retained.get('user_guidance', []))
    else:
        for identity, value in current.items():
            if value.get('turn_input') and value['status'] == 'pending':
                # Queued/uncertain native submissions cannot be resent at a new
                # stage. Only an explicit never-submitted receipt releases it.
                continue
            revoked = revocations.get(identity)
            if revoked is not None and revoked['effective_step'] <= step:
                continue
            if (value['status'] == 'applied' and value.get('scope') == 'research'
                    and value['target'] in {'global', role} and (value['effective_step'] or 1) <= step):
                values.append(value)
            elif (value['status'] == 'pending'
                    and value['target'] in {'global', role} and (value['effective_step'] or 1) <= step):
                values.append(dict(value, status='applied', applied_step=step, applied_role=role))
    return sorted(values, key=lambda row: row.get('sequence', 0))


@contextmanager
def binding_from_base(root, step, role, retained, *, base):
    with binding_facts_from_base(root,step,role,retained,base=base) as (values,current,_):
        yield values,current


@contextmanager
def binding_facts_from_base(root, step, role, retained, *, base, sources=None):
    """Keep current facts under the original lock through publication and accept."""
    with budget._ledger_writer_from_base(root, base=base):
        current, revocations = load_binding_facts(root, retained=retained)
        head, current = _settle_accepted(root, base=base, current=current, sources=sources)
        yield select_binding(step, role, retained,
            current=current, revocations=revocations), current, head


def _settle_accepted(root, *, base, current, sources=None):
    """Finish accepted bindings under the existing writer before future mutation."""
    from . import accepted_budget
    head = accepted_budget.recover(root, accepted_budget.load(root, base=base))
    accepted = head.current_job
    if accepted is not None:
        known = sources.get(accepted['step']) if sources is not None else None
        if known is None:
            job = contracts.read_accepted_job(root, accepted['step'], head=head)
        else:
            if (known.get('seal', {}).get('job_ref') != accepted['job_ref']
                    or known['job']['step'] != accepted['step'] or known['job']['role'] != accepted['role']
                    or Path(known['owner'].original_root) != Path(root)):
                raise ValueError('Loaded guidance owner differs from the accepted current job')
            job = known['job']
        values = job.get('user_guidance', [])
        inherited = _inherited_binding(root, job)
        for value in values:
            identity = value['guidance_id']
            if identity in inherited:
                continue
            if identity not in current:
                current[identity] = contracts.read(contracts.regular(_path(root, identity)))
        settled = apply_job(root, job, current=dict(current, **inherited))
        current = {identity: value for identity, value in settled.items()
            if identity not in inherited or identity in current}
    return head, current


def application_updates(job, *, current):
    """Validate the exact bound guidance and return pending writes."""
    updates = {}
    for value in job.get('user_guidance', []):
        identity = value['guidance_id']
        if identity not in current:
            raise ValueError('Current guidance original is required')
        original = current[identity]
        if original['revision'] != value['revision']:
            raise ValueError('Frozen guidance revision changed')
        if original['status'] == 'pending':
            pending = dict(value, status='pending')
            pending.pop('applied_step', None)
            pending.pop('applied_role', None)
            if original != pending:
                raise ValueError('Frozen guidance differs from its exact pending original')
            updates[identity] = value
        elif original != value:
            raise ValueError('Frozen guidance differs from its exact applied original')
    return updates


def write_application(root, updates):
    for identity, value in updates.items():
        contracts.write(_path(root, identity), value)


def apply_job(root, job, *, current):
    """Apply the advice bound to this published task under its accept lock.

    A retained task repeats this exact write after an interrupted publication;
    no other job needs to be opened to establish its binding.
    """
    updates = application_updates(job, current=current)
    write_application(root, updates)
    return dict(current, **updates)


def public(job):
    if not job.get('user_guidance'):
        return {}
    return dict(user_guidance=dict(
        instruction='These are user statements. Preserve the original goal and distinguish explicit goal changes from soft advice. They grant no execution permission, scientific qualification or mandatory scientific choice. You may decline advice for scientific reasons in your ordinary reasoning.',
        statements=[{key: row[key] for key in ('text', 'kind', 'target', 'effective_step', 'scope')}
                    for row in job['user_guidance']]))
