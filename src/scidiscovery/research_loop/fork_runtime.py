"""Child-local accounting and exact bootstrap for historical-task forks."""
import copy
import sys
from pathlib import Path


FROZEN_TASK_SETTINGS = (
    'search_policy', 'search_policy_origin', 'role_guidance', 'node_budget_policy',
    'node_budget_policy_origin', 'role_budget_policy', 'correction_policy',
    'portfolio_policy', 'worker_fragment_policy', 'candidate_nomination_policy', 'candidate_audit_policy',
    'selection_policy', 'decision_contract_version',
    'selection_protocol', 'node_budget_mode', 'experiment_mode', 'allow_early_receipt', 'execution_config', 'history_observer',
    'delivery_policy', 'delivery_review_policy', 'resume_policy', 'model', 'reasoning_effort', 'service_tier', 'role_profiles',
    'native_backend', 'native_options', 'native_launcher_argv', 'role_backends', 'max_output_item_bytes', 'max_output_total_bytes',
    'final_a_completion_policy', 'storage_policy',
    'skills', 'worker_profiles', 'role_profile_declarations', 'project',
    'supervision_policy', 'supervision_budget_basis',
)


def _legacy_pi_permissions(row):
    return (sys.platform == 'darwin' and row.get('native_backend') == 'pi'
        and row['native_permissions']['enforcement']['workspace'] in {
            'host_readonly_mounts', 'host_workspace_mounts_with_readonly_originals'})


def changed_task_settings(source, child):
    changed = [key for key in FROZEN_TASK_SETTINGS if source.get(key) != child.get(key)]
    if 'role_backends' in changed:
        from . import backends
        # Old Darwin Pi rows described Linux mounts. Only the host's derived
        # enforcement and authorship may change, never the declared options.
        expected = dict(source.get('role_backends') or {})
        for role, row in expected.items():
            if _legacy_pi_permissions(row):
                expected[role] = dict(row, native_permissions=backends.permission_summary(row),
                    native_capabilities=dict(row['native_capabilities'], complete_native_authorship=False))
        if expected and expected == child.get('role_backends'):
            changed.remove('role_backends')
    return changed


def _validate_selected_settings(selected, settings):
    changed = changed_task_settings(selected['settings'], settings)
    if changed:
        raise ValueError('Fork selected task configuration changed: ' + ', '.join(changed))


def preflight_selected_settings(root, settings, *, head, step=None):
    """Check a proposed snapshot only while the selected task is unbound."""
    if not is_fork(root):
        return
    from . import configuration_updates, fork_sources, originals
    manifest = originals._manifest(root)
    if manifest is None:
        raise ValueError('Fork manifest identity changed')
    selected_step = manifest['source']['step']
    if step is not None and step != selected_step:
        return
    if head.row(f'job/{selected_step:03d}') is not None:
        return
    reserved = configuration_updates._reservation(root, selected_step, head=head)
    if reserved is not None:
        configuration_updates.policy_for_job(root, reserved, base=head.base, head=head)
        return
    selected = fork_sources.selected_task(root)
    _validate_selected_settings(selected, settings)


def is_fork(root):
    path = Path(root) / 'host-runtime/fork/manifest.json'
    return path.exists() or path.is_symlink()


def local_steps(root, *, include_native=False):
    from . import accepted_budget
    return local_steps_from_head(root, head=accepted_budget.read(root), include_native=include_native)


def local_steps_from_head(root, *, head, include_native=False):
    """Enumerate local jobs, optionally retaining orphan native originals too."""
    from . import contracts as c
    steps = set(head.job_steps())
    directory = Path(root) / 'jobs'
    for path in directory.iterdir() if directory.exists() else ():
        if path.suffix != '.json':
            continue
        if (not path.stem.isascii() or not path.stem.isdecimal()
                or path.name != f'{int(path.stem):03d}.json' or int(path.stem) <= 0):
            raise ValueError('Scientific job namespace changed')
        c.regular(path)
    if include_native:
        # Only this instance's physical records count. Fork inherited objects
        # live under host-runtime/fork and never enter local consumption/guards.
        directory = Path(root) / 'native-evidence'
        if directory.is_symlink():
            raise ValueError('Native original namespace changed')
        for path in directory.iterdir() if directory.exists() else ():
            intent = path / 'native-intent.json'
            if not intent.exists() and not intent.is_symlink():
                continue
            if (not path.name.isascii() or not path.name.isdecimal()
                    or path.name != f'{int(path.name):03d}' or int(path.name) <= 0
                    or path.is_symlink() or not path.is_dir()):
                raise ValueError('Native original namespace changed')
            c.regular(intent)
            steps.add(int(path.name))
    return sorted(steps)


def bootstrap(root):
    if not is_fork(root):
        return None
    from . import originals
    # Fork creation validates and freezes this manifest. Resuming its saved
    # route does not reopen the inherited closure or its original files.
    boot = copy.deepcopy(originals._manifest(root)['bootstrap'])
    boot['route']['evidence_return'] = _bound_return(
        boot['route'].get('evidence_return'), boot['selected_task_ref']['origin_identity'])
    return boot


def _bound_ref(ref, origin):
    return dict(ref, origin_identity=ref.get('origin_identity', origin))


def _bound_return(value, origin):
    """Bind host proof refs without changing the frozen original route."""
    result = copy.deepcopy(value)
    if isinstance(result, dict):
        for field in ('request', 'unavailable', 'review'):
            if isinstance(result.get(field), dict) and 'path' in result[field]:
                result[field] = _bound_ref(result[field], origin)
    return result


def node_count(root, numbers):
    """Fork logical labels do not consume a new action allowance."""
    if is_fork(root):
        bootstrap(root)
        return len(numbers)
    return max(numbers, default=0)


def source_job(root, step):
    from . import originals
    return originals.source_job(originals.node(root, step))


def source_record(root, step, name):
    from . import originals
    return originals.source_record(originals.node(root, step), name)


def science_steps(root, before_step):
    from . import originals
    return [source.step for source in originals.source_sequence(root, before_step)
        if not originals.source_job(source).get('final_only')]


def _selected_identity(selected):
    return dict(job=selected['source_job_ref'], task=selected['source_task_ref'])


def ensure_phase(root, boot):
    """Only start creates a fresh child closeout journal; source events stay history."""
    from . import accepted_budget, budget, contracts as c, delivery, fork_sources, originals
    head=accepted_budget.read(root)
    if head['prefix']['cutoff']>=boot['next_step'] or head['closeout'] is not None:
        return
    selected = fork_sources.selected_task(root)
    job = selected['job']
    c.require_task_view_version(job)
    if not job.get('final_only') and job.get('purpose') != 'closeout':
        return
    boundary = selected.get('phase_original_ref')
    if boundary is None:
        raise ValueError('Selected final task lacks its exact original phase boundary')
    original = c.read(originals.resolve_ref(originals.source_for_ref(selected['source'], boundary), boundary))
    if original['kind'] != 'closeout_begin' or job.get('source_cutoff', job.get('final_report', {}).get('source_cutoff')) != original['source_cutoff']:
        raise ValueError('Selected task changed its exact original closeout cutoff')
    budget.begin_closeout(root, original['source_cutoff'], boot['next_step'], original['stop_reason'],
        delivery_sources=delivery.rebind_sources(root, original.get('delivery_sources')),
        preparation_seconds=original['preparation_seconds'],
        final_only=job.get('final_only', False), stopped_original=original.get('stopped_original'))


def _load_selected_base_facts(root, selected, *, base, policy, head, bind_inputs=False):
    """Own selected-input reads and acceptance using the entrypoint's policy."""
    from . import contracts as c, configuration_updates, execution_authority, qualification, originals
    job = copy.deepcopy(selected['job'])
    revision = policy
    _validate_selected_settings(selected, revision)
    binding = configuration_updates._reservation(root, job['step'], head=head)
    job.pop('configuration_revision', None)
    if binding is not None and binding['configuration_revision'] is not None:
        job['configuration_revision'] = binding['configuration_revision']
    from . import skill_supply
    skill_supply.for_job(selected['settings'], selected['job'])
    if revision.get('skills') is not None:
        job['skill_binding'] = skill_supply.binding(revision, job)
    job['public_root'] = revision['public_root']
    if bind_inputs and job.get('project') and not job.get('formal_review'):
        if sys.platform == 'darwin':
            job['project_view'] = 'macos_links_v1'
        else:
            job.pop('project_view', None)
    if job['goal_text'] != revision['objective']:
        raise ValueError('Fork cannot replace the selected original scientific objective')
    job['fork_source'] = _selected_identity(selected)
    admitted=head.row(f'job/{job["step"]:03d}')
    # Formal review keeps the exact request's neutral input boundary. The
    # child's accepted host prefix must not rewrite that frozen review context.
    if not job.get('formal_review'):
        job['history']['prefix']=copy.deepcopy(head['prefix'] if admitted is None else admitted['prefix'])
        job['history']['breadth_snapshot']=copy.deepcopy(head['search_ref'] if admitted is None else admitted['input_search_ref'])
    if (job.get('search') or {}).get('breadth'):
        job['search']['breadth']['catalog']['prefix']=copy.deepcopy(job['history']['prefix'])
    if job.get('delivery_sources') is not None:
        from . import delivery
        job['delivery_sources'] = delivery.rebind_sources(root, job['delivery_sources'], job=job)
    origin = selected['source'].origin_identity
    for field in ('source_provenance', 'formal_review', 'candidate_audit'):
        if isinstance(job.get(field), dict) and 'path' in job[field]:
            job[field] = _bound_ref(job[field], origin)
    if 'evidence_return' in job:
        job['evidence_return'] = _bound_return(job['evidence_return'], origin)
    if 'formal_review_choices' in job:
        from . import backends
        choices = job['formal_review_choices']
        choices['unavailable'] = [dict(ref, origin_identity=ref.get('origin_identity', origin))
            for ref in choices['unavailable']]
        parent = backends.role_settings(selected['settings'], job=job)
        child = backends.role_settings(revision, job=job)
        if (_legacy_pi_permissions(parent) and choices['launcher_supported'] is True
                and parent['native_capabilities']['complete_native_authorship'] is True
                and child['native_capabilities']['complete_native_authorship'] is False):
            choices['launcher_supported'] = False
    job.pop('normal_resume', None)
    if job.get('purpose') == 'closeout' or job.get('final_only'):
        from . import budget
        begin = budget.closeout_state(root)['begin']
        if begin is None or begin['first_step'] != job['step']:
            raise ValueError('Fork closeout task lacks its new child boundary')
        job['closeout_begin'] = dict(seq=begin['seq'],
            **c.record_ref(Path(root) / 'control-ledger' / f'{begin["seq"]:06d}.json'))
    job.pop('execution_authority', None)
    job.pop('execution_qualifications', None)
    source, original = selected['source'], selected['job']
    document = (qualification._source_read(source, original['source_provenance'])
        if original.get('source_provenance') is not None else
        dict(version=1, step=original['step'], edges=[], scope=qualification.SCOPE))
    producers = {edge['step']: originals.dependency(source, edge['step'], seal_ref=edge['seal'])
        for edge in document['edges'] if edge['kind']=='producer'}
    inputs = qualification.fork_input_facts(source,original,document=document,
        producer_origins={step:owner.origin_identity for step,owner in producers.items()})
    if bind_inputs:
        job['source_provenance'], document = qualification.bind_inputs_from_facts(root,job,facts=inputs)
    else:
        job['source_provenance'] = qualification._ref(root,
            c.host_record(c.workspace(root, job['step'])) / 'input-provenance.json')
        document = qualification.validate_inputs_from_facts(root,job,facts=inputs)
    job['source_restrictions'] = qualification.status_from_facts(job,document,facts=inputs)
    sources = dict(selected['material_sources'])
    from . import delivery_review, handoff_state
    scoped=delivery_review.binding(job)
    review_policy=selected['settings'].get('delivery_review_policy')
    review_steps=([int(Path(ref['path']).parts[2]) for ref in job.get('direct_refs', [])]
        if job.get('delivery_review_state') is not None or (review_policy or {}).get('rework_enabled') is True
        else [scoped['step']] if scoped is not None else [])
    for step in review_steps:
        known=sources.get(step)
        owner=(known or {}).get('owner') or producers.get(step)
        if owner is None:
            owner=originals.dependency(source,step)
        facts=handoff_state.sealed_facts(root,step,base=base,owner=owner,known=known)
        sources[step]=handoff_state.source_facts_from_sealed(root,facts,head=head,resolve_choices=False)
    delivery_review.validate_parent(job,sources)
    delivery_review.validate_state_parent(job,sources=sources,selected=review_policy)
    c.validate_worker_delivery_owner(job,selected['settings'])
    c.validate_worker_review_consultation(job,selected['settings'])
    if policy.get('execution_authority_policy') is not None:
        for reference in job['direct_refs']:
            step = int(Path(reference['path']).parts[2])
            owner = producers[step] if step in producers else originals.dependency(source, step)
            if step not in sources:
                sources[step] = dict(owner=owner)
    authority = execution_authority.job_facts(root,job,base=base,policy=policy,sources=sources)
    execution_authority.bind_job(root,job,facts=authority)
    return job, dict(inputs=inputs, authority=authority, sources=sources, admitted=admitted is not None)


def selected_science_view(root, job):
    from . import contracts as c, fork_sources, qualification, user_guidance
    selected = fork_sources.selected_task(root)
    if job.get('fork_source') != _selected_identity(selected):
        raise ValueError('Fork task lost its exact scientific original')
    policy = c.settings(Path(root), job) if job.get('execution_authority') is not None else {}
    qualified = [qualification._read(root, ref)['subject']['material']['path']
        for ref in job.get('execution_qualifications', [])[:3]]
    return _selected_science_view(job,selected=selected,policy=policy,qualified=qualified)


def _selected_science_view(job, *, selected, policy, qualified):
    from . import contracts, shared_input_views, user_guidance
    # This comparison also serves sealed child reads. Run admission owns the
    # current-version gate; the original task retains its frozen shape here.
    original=selected['job']
    version=job.get('task_view_version')
    if (type(version) is not type(original.get('task_view_version'))
            or version!=original.get('task_view_version')):
        raise ValueError('Fork task changed its frozen scientific task view version')
    view = copy.deepcopy(selected['science_task'])
    shared_input_views.validate_task_from_facts(original,view)
    if job.get('project_view') != original.get('project_view'):
        view['project'] = contracts.project_view(job)
    if ((original.get('formal_review_choices') or {}).get('launcher_supported') is True
            and job['formal_review_choices']['launcher_supported'] is False):
        view.pop('formal_review_capability', None)
    if not job.get('formal_review'):
        expected=contracts.public_source_restrictions(original,original.get('source_restrictions'))
        actual=view.get('source_restrictions')
        if (isinstance(expected,dict) and 'direct_input_count' in expected
                and (not isinstance(actual,dict) or type(actual.get('direct_input_count')) is not
                    type(expected['direct_input_count']))):
            raise ValueError('Fork scientific original changed its source restrictions')
        if actual!=expected:
            raise ValueError('Fork scientific original changed its source restrictions')
    view.pop('user_guidance', None)
    view.update(user_guidance.public(job))
    view.pop('execution_authority', None)
    if job.get('execution_authority') is not None:
        view['execution_authority'] = dict(
            status='trusted_gate_required' if policy.get('execution_resource_policy') else 'authority_only_production_gate_unavailable',
            qualified_materials=qualified[:3],
            qualified_materials_omitted_count=max(0, len(job.get('execution_qualifications', [])) - 3),
            instruction='Choose scientific materials through the existing selection. Control binds exact review and execution identities; ordinary pass text grants nothing. Decisions alone do not dispatch or add budget.')
    if 'source_restrictions' in job:
        view.pop('source_restrictions', None)
        restrictions = (copy.deepcopy(job['source_restrictions']) if job.get('formal_review')
            else contracts.public_source_restrictions(job, job['source_restrictions']))
        if restrictions is not None:
            if job.get('formal_review') and 'scope' in (selected['science_task'].get('source_restrictions') or {}):
                restrictions['scope']=selected['science_task']['source_restrictions']['scope']
            view['source_restrictions'] = restrictions
    return view


def _selected_files(root, selected):
    from . import contracts as c, fork_sources, originals, project_layout
    manifest = originals._manifest(root)
    source = selected['source']
    layout=project_layout.code_roots(selected['job'].get('project'),c.workspace(Path(source.original_root),source.step))
    prefixes=[row['source'].relative_to(source.original_root).as_posix()+'/' for row in layout['editable']]
    for entry in manifest['entries']:
        if (entry['origin_identity'] == source.origin_identity
                and entry['visibility'] == 'private_snapshot'):
            path = originals.relative(entry['path'])
            # Native handoff drafts stay inert in the existing private entry.
            # A child starts its own accepted native chain in a clean namespace.
            if any(path.startswith(prefix) for prefix in prefixes):
                yield path, originals.resolve_ref(source, entry), entry


def build_selected_job(root, step):
    """Prepare the frozen task and restore its inert, writable current drafts."""
    from . import accepted_budget, contracts as c, configuration_updates, fork_sources, user_guidance
    root = Path(root)
    selected = fork_sources.selected_task(root)
    if step != selected['job']['step']:
        raise ValueError('Fork bootstrap cannot select another logical task')
    c.require_task_view_version(selected['job'])
    base=c.settings(root)
    _, frozen, head=configuration_updates.bind_new_job_facts(root,step,base=base)
    from . import budget, handoff_state
    with budget._ledger_writer_from_base(root,base=base):
        acceptance=accepted_budget.job_acceptance_facts(root,step,base=base)
        if acceptance['prior'] is not None:
            head=acceptance['state']
            job=c.read_accepted_task(root,step,head=head)['job']
            inherited = user_guidance.inherited_binding_from_selected(job, selected)
            guidance_current, _ = user_guidance.load_binding_facts_from_inherited(
                root, retained=job, inherited=inherited)
            accepted_budget.accept_job_from_facts(root,step,job,facts=acceptance,
                guidance_current=guidance_current)
        else:
            job=None
    if job is not None:
        job=handoff_state.material_inputs(root,job,sources=selected['material_sources'],base=base,source=None)
        _load_selected_job_facts(root,c.workspace(root,step),job,
            base=base,policy=frozen,head=head,selected=selected)
        from . import skill_supply
        skill_supply.project(root,frozen,job)
        return job
    # First admission verifies copied controls/drafts. Scientific inputs are
    # checked through their original bindings by their actual consumers.
    selected = fork_sources.selected_task(root, full=True, material_sources=selected['material_sources'])
    work = c.workspace(root, step)
    work.mkdir(parents=True, exist_ok=True)
    (work / 'work').mkdir(exist_ok=True)
    (work / 'artifacts').mkdir(exist_ok=True)
    if selected['job'].get('project') is not None:
        from . import project_layout
        for row in project_layout.code_roots(selected['job']['project'],work)['editable']:
            row['source'].mkdir(parents=True,exist_ok=True)
    from . import storage_policy as storage
    from scidiscovery import archive_io as files
    context=storage.Deadline(65 if frozen['max_seconds'] is None else frozen['max_seconds'])
    inventory=storage.Inventory(frozen.get('storage_policy'),context=context)
    for relative, source, entry in _selected_files(root, selected):
        inventory.entry();inventory.file(entry['size_bytes'])
        destination=root/relative
        if destination.exists():
            c.regular(destination)
            continue
        files.copy_original(source,root/relative,dict(entry,kind='file'),context=context)
    job, facts = _load_selected_base_facts(root,selected,base=base,policy=frozen,head=head,bind_inputs=True)
    c.delivery_catalogue(work, job, publish=True)
    if job.get('engineering_repair'):
        from . import engineering, originals
        for path, proof in engineering.repair_inputs(job):
            inventory.entry(); inventory.file(proof['size_bytes'])
            source = originals.resolve_ref(selected['source'], dict(
                path=f'project/nodes/{step:03d}/{path}', size_bytes=proof['size_bytes']), context=context)
            c._bind_original(source, work/path, root=root, policy=frozen.get('storage_policy'),
                             context=context, size_bytes=proof['size_bytes'], source_kind='mutable')
    # Review inputs remain neutral; general advice waits for the next legal task.
    if job.get('formal_review'):
        statements = selected['job'].get('user_guidance', [])
        if statements:
            job['user_guidance'] = copy.deepcopy(statements)
    with user_guidance.binding_facts_from_base(root,step,job['role'],job if job.get('formal_review') else None,
            base=base) as (statements,guidance_current,binding_head):
        if not job.get('formal_review'):
            previous = copy.deepcopy(selected['job'].get('user_guidance', []))
            combined = previous + [row for row in statements
                if row['guidance_id'] not in {item['guidance_id'] for item in previous}]
            if combined:
                job['user_guidance'] = combined
            guidance_current = dict(guidance_current,
                **{row['guidance_id']: row for row in previous})
        acceptance=accepted_budget.job_acceptance_from_head(step,head=binding_head)
        _publish_selected(root,work,job,selected=selected,policy=frozen,facts=facts,
            acceptance=acceptance,guidance_current=guidance_current)
    from . import skill_supply
    skill_supply.project(root, frozen, job)
    return job


def _publish_selected(root, work, job, *, selected, policy, facts, acceptance, guidance_current):
    from . import contracts as c
    return c.publish_task(root,job,
        science_task=_selected_science_view(job,selected=selected,policy=policy,
            qualified=facts['authority']['qualified_materials']),
        result_schema=c.result_schema(job['role'],job['handoff_protocol'],
            'selection' in job,**c.response_options(job)),
        facts=acceptance,guidance_current=guidance_current)


def validate_selected_job(root, work, job):
    """Validate exact inherited inputs rather than reconstructing a later context."""
    from . import accepted_budget, contracts as c, fork_sources
    base=c.settings(root)
    head=accepted_budget.load(root,base=base)
    policy=c.settings_for_job(root,job,base=base,head=head)
    selected=fork_sources.selected_task(root)
    _load_selected_job_facts(root,work,job,base=base,policy=policy,head=head,selected=selected)


def _load_selected_job_facts(root, work, job, *, base, policy, head, selected, preparing_author=False):
    """Own selected-job reads and validation, then return accepted facts."""
    from . import contracts as c, execution_authority, handoff_state, originals
    expected, facts = _load_selected_base_facts(root,selected,base=base,policy=policy,head=head)
    # Already accepted child tasks retain their published platform view.
    if expected.get('project') and not expected.get('formal_review'):
        if job.get('project_view') == 'macos_links_v1':
            expected['project_view'] = 'macos_links_v1'
        elif 'project_view' not in job:
            expected.pop('project_view', None)
    original_statements = expected.pop('user_guidance', [])
    actual = copy.deepcopy(job)
    statements = actual.pop('user_guidance', [])
    if 'execution_qualifications' in expected and facts['admitted']:
        # validate_job checks the exact original list below. Rebuilding it
        # for a new fork deliberately excludes historical host-only passes.
        expected.pop('execution_qualifications')
        actual.pop('execution_qualifications', None)
    if actual != expected or statements[:len(original_statements)] != original_statements:
        raise ValueError('Fork task differs from its exact selected input contract')
    if job.get('formal_review') and statements != original_statements:
        raise ValueError('Formal review cannot inherit general fork advice')
    for statement in statements[len(original_statements):]:
        from . import user_guidance
        if (statement.get('applied_step') != job['step'] or statement.get('applied_role') != job['role']
                or c.read(c.regular(user_guidance._path(root, statement['guidance_id']))) != statement):
            raise ValueError('Fork advice differs from its exact applied user original')
    source=selected['source']
    c.delivery_catalogue(work, job, publish=False)
    registration = c._active_inputs(root, work, preparing_author=preparing_author)
    for ref in job.get('global_materials', []):
        # Relative globals still name the selected ancestor's declared input.
        logical = f'project/nodes/{source.step:03d}/' + ref['path']
        original = originals.resolve_ref(source, dict(path=logical, size_bytes=ref['size_bytes']))
        c._check_display(registration, work, ref, original)
    for ref in job.get('direct_refs', []):
        original = originals.resolve_ref(source,dict(ref,path=f'project/nodes/{source.step:03d}/'+ref['path']))
        if registration is None:
            c._check_display(None, work, ref, original)
        else:
            registration(ref, original, parent=True)
    for ref in job.get('history', {}).get('execution_recovery_materials', []):
        # Recovery outputs can belong to an earlier fork origin. Select the
        # same declared material as the input view, even for private omissions.
        original = originals.material_path(root, ref)
        c._check_display(registration, work, ref, original)
    materials = handoff_state.material_paths(root, job, sources=facts['sources'])
    for ref in job['direct_materials']:
        c._check_display(registration, work, ref, materials[ref['path']], sources=facts['sources'])
    for ref in job.get('direct_originals',job.get('direct_refs',[])):
        step=int(Path(ref['path']).parts[2])
        parent=facts['sources'].get(step)
        producer=parent['owner'] if parent is not None else originals.dependency(source,step)
        if parent is not None and 'seal' in parent:
            seal=parent['seal']
        else:
            seal=c.read(originals.source_record(producer,'result-identity.json'))
            if parent is not None:parent['seal']=seal
        if ref['size_bytes']!=seal['raw_ref']['size_bytes']:
            raise ValueError('Fork direct original changed its exact producer')
        originals.resolve_ref(producer,seal['raw_ref'])
    execution_authority.validate_job(root,job,facts=facts['authority'])
    request=selected['job'].get('supervision_request')
    inherited_prefix=selected['job']['history']['prefix']
    if (job['role']=='A' and isinstance(request,dict)
            and head['prefix']==job['history']['prefix']
            and all(head['prefix'][field]==inherited_prefix[field]
                for field in ('tip','cutoff','count'))):
        # Exact selected job, immutable input cut and frozen policy were verified
        # above. This fact carries inherited admission, never caller permission.
        # Completion observations and automatic A costs remain child-local.
        facts['inherited_supervision_admission']=True
    return facts
