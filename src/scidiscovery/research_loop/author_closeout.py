"""One explicitly authorized fresh author turn over stopped W originals.

This is an operator closeout, not a retroactive resume policy or experiment retry.
The old outcome, incomplete meter and every accepted experiment remain original.
"""
import json
from pathlib import Path

from . import budget_limits, configuration_updates
from . import contracts as c


def _context_projection(path, value, references, source_text):
    """Only known framework documents receive a scientific display projection."""
    from . import candidate_refs,history
    parts=Path(path).parts
    if parts[:2]==('inputs','parents') and parts[-1]=='conclusion.json':
        reported = candidate_refs.public_science_fields(value, references)
        return c.scientific_projection(reported, str(Path(path).parent / 'scientific-original.json'))
    if len(parts)==5 and parts[:3]==('inputs','history','nodes'):
        step=int(parts[3]);part=int(Path(parts[4]).stem)
        text=source_text[step]
        return dict(value,text=text[(part-1)*history.TEXT_CHARS:part*history.TEXT_CHARS])
    if parts[:3]==('inputs','history','experiments'):
        value=dict(value,experiments=[{key:item for key,item in row.items()
            if key not in {'retirement_proof','native_originals','native_originals_index'}} for row in value['experiments']])
    return candidate_refs.public_fields(value,references)


def _context_sources(root, job, *, source_facts, base, head):
    from . import candidate_refs,lineage
    projection=lineage.load_source_records(root,job['step'],source_facts=source_facts,
        base=base,head=head,job=job)
    references=candidate_refs.references(projection['records'])
    texts={}
    for source in projection['sources']:
        step=source[0]['step']
        if not references:texts[step]=source_facts[step]['raw_text']
        else:
            public=c.scientific_projection(candidate_refs.public_science_fields(source[1],references),
                f'inputs/history/nodes/{step:03d}/scientific-original.json')
            texts[step]=json.dumps(public,ensure_ascii=False,allow_nan=False)
    return references,texts


def _load_context_inputs(root, job, *, input_policy=None):
    if input_policy is None:
        from . import accepted_budget
        base = c.settings(root)
        head = accepted_budget.load(root, base=base)
        input_policy = dict(base=base, head=head, policy=c.settings_for_job(root, job, base=base, head=head))
    inputs = c.load_validated_input_facts(root, c.workspace(root, job['step']), job,
                                          preparing_author=True, **input_policy)
    return input_policy, inputs


def _known_context_original(root, job, item, *, inputs):
    """Reuse a frozen direct edge only when its full source declaration agrees."""
    from . import originals
    sources=inputs['sources']
    for reference in job['direct_refs']:
        step = int(Path(reference['path']).parts[2])
        if step not in sources:continue
        facts = sources[step]
        expected = dict(reference, source=str(facts['raw_path']))
        if item['source'] != expected:continue
        path = originals.resolve_ref(facts['owner'], facts['seal']['raw_ref'])
        return path, facts['payload']
    for reference in job.get('direct_originals', []):
        step = int(Path(reference['path']).parts[2])
        if step not in sources:continue
        facts = sources[step]
        expected = dict(path=str(Path(reference['path']).parent/'scientific-original.json'),
            source=str(facts['raw_path']), size_bytes=reference['size_bytes'])
        if item['source'] != expected:continue
        path = originals.resolve_ref(facts['owner'], facts['seal']['raw_ref'])
        return path, facts['payload']
    for reference in [*job['direct_materials'],*job['global_materials']]:
        known=_creation_input(reference,job,inputs=inputs)
        if known is not None and item['source']==dict(reference,source=str(known[0])):
            return known
    return None


def _creation_input(row, job, *, inputs):
    """Project a complete frozen input row through its owner's accepted facts."""
    if row in job['direct_refs']:
        source=inputs['sources'][int(Path(row['path']).parts[2])]
        return source['raw_path'], source['payload']
    if row in job['direct_materials'] and row['path'] in inputs['inputs']['material_paths']:
        return inputs['inputs']['material_paths'][row['path']], None
    if row in job['global_materials'] and row['path'] in inputs.get('global_paths', {}):
        return inputs['global_paths'][row['path']], None
    return None


def _context_reference(root, path, size_bytes):
    """A scientific source descriptor, separate from root-relative control refs."""
    return dict(path=str(Path(path)), source=str(Path(path)), size_bytes=size_bytes)


def _context_source(root, reference):
    from . import originals
    return (originals.material_path(root, reference) if 'source' in reference
        else _check(root, reference))


def _context_compiler(root, job, item, *, controls_only=True, with_identity=False):
    """A permanent compiler identity never depends on an earlier export inode."""
    from . import execution_inputs
    if item['source'] != item['compiler']:
        raise ValueError('Author compiler source is not its exact frozen input')
    if item['material'] not in job['direct_materials']:
        raise ValueError('Author compiler source is not a frozen input')
    compiler = execution_inputs.verify_compilation(root, item['compiler'], material=item['material'],
        client_binding=item.get('client_binding'), controls_only=controls_only)
    if item.get('code_version') != compiler.get('code_version') or 'code_version' not in compiler:
        raise ValueError('Author compiler scientific code version changed')
    owner = c.read(_check(root, compiler['job']))
    call_id = execution_inputs._compiler_call_id(root, owner['step'], item['compiler'])
    return (compiler, owner['step'], call_id) if with_identity else compiler


def _context_code(root, job, item, *, controls_only=True, experiment_config=None):
    """Interpret only an existing compiler or exact retained accepted-call entry."""
    if item['kind'] == 'compiler_author':
        _, step, call_id = _context_compiler(root, job, item,
            controls_only=controls_only, with_identity=True)
        return step, call_id
    from . import code_versions, experiments as e
    source = _check(root, item['source'])
    accepted = c.read(source)
    call_id = accepted['call_id']
    config = (c.read(c.regular(Path(root) / 'native-evidence' / f'{job["step"]:03d}' / 'experiment-config.json'))
        if experiment_config is None else experiment_config)
    records = Path(root) / 'host-runtime/experiment-control' / f'{job["step"]:03d}' / 'records'
    expected = records / 'calls' / call_id / 'accepted.json'
    if (source != expected or accepted['scope'] != config['scope']
            or accepted['interface'] != config['execution_interface']
            or accepted.get('code_version') != item['code_version']
            or e._code_version_binding(config, accepted) != Path(root)):
        raise ValueError('Author scientific code lost its exact accepted call')
    code_versions._version(item['code_version'])
    if not controls_only:
        code_versions.verify(root, step=job['step'], call_id=call_id, code_version=item['code_version'])
    return job['step'], call_id


def omit_input(name):
    """Private recovery controls remain outside the Author's public view."""
    parts = Path(name).parts
    return (parts[:3] == ('inputs', 'history', 'recoveries') or
            parts[:2] == ('inputs', 'recovered') and ('originals' in parts or parts[-1] == 'retirement.json'))


def science_context(root, job, record, *, permit=None, attempt=None):
    """A new author reads independent displays; retained task inputs stay frozen."""
    terminal = terminal_facts(root, job['step'], with_records=True) if permit is not None else None
    return _write_science_context(root, job, record, terminal=terminal,
        context_inputs=_load_context_inputs(root, job))[0]


def _write_science_context(root, job, record, *, terminal, context_inputs):
    root=Path(root);work=c.workspace(root,job['step']);record=Path(record)
    input_policy, inputs = context_inputs
    references,texts=_context_sources(root,job,
        source_facts=inputs['sources'],base=input_policy['base'],head=input_policy['head'])
    from . import accepted_prefix, candidate_refs, originals
    public=record/'author-science-context';public.mkdir()
    from . import shared_input_views
    shared_input_views.dynamic_root(root,public,'retained-implementations')
    original_task=work/'science-task.json'
    target=public/'science-task.json'
    task=candidate_refs.public_fields(inputs['task_view'],references)
    c.write(target,task);target.chmod(0o400)
    entries=[dict(kind='task',source=_ref(root,original_task),display=_ref(root,target))]
    history_inputs=accepted_prefix.input_rows(job)
    input_rows={item['path']: item for item in [*job['global_materials'], *job['direct_materials'],
        *job['direct_refs'], *history_inputs, *job['history'].get('execution_recovery_materials', [])]}
    paths={item['path']:'source' for item in [*job['global_materials'],*job['direct_materials']]}
    compiled={}
    compiler_owners={}
    from . import execution_inputs,qualification,handoff_state
    for material in job['direct_materials']:
        parts=Path(material['path']).parts
        source=(inputs['sources'].get(int(parts[2])) if len(parts)>=5 and parts[:2]==('inputs','parents')
            else None)
        if source is not None and 'seal' in source:
            seal=source['seal']
        else:
            producer=execution_inputs._producer(root,material)
            seal=qualification._read(root,producer['producer_seal'])
        matches=[item for item in seal.get('compiled_implementations',[]) if item['material']==material]
        if not matches:continue
        if len(matches)!=1:raise ValueError('Author scientific implementation is ambiguous')
        binding=matches[0]
        compiler=execution_inputs.verify_compilation(root,binding['compiler'],material=material,
            client_binding=binding.get('client_binding'))
        compiled[material['path']]=dict(material=material,binding=binding,compiler=compiler)
        paths[material['path']]='compiler_author'
        # The input owner already loaded this sealed compiler task. Its raw
        # job retains material references; expand that exact view once here.
        if source is None or 'seal' not in source:
            raise ValueError('Author compiler owner is absent from loaded input facts')
        owner_source=source['owner']
        owner_ref=compiler['job']
        owner_path=Path(owner_source.original_root)/owner_ref['path']
        if (Path(owner_ref['path']).is_absolute()
                or owner_ref['path']!=f"jobs/{source['job']['step']:03d}.json"
                or source['seal']['job_ref']!={'path':str(owner_path)}
                or 'origin_identity' in owner_ref and owner_ref['origin_identity']!=owner_source.origin_identity):
            raise ValueError('Author compiler changed its exact loaded task owner')
        owner_key=(owner_source.origin_identity['goal_id'],str(owner_path))
        if owner_key not in compiler_owners:
            compiler_owners[owner_key]=handoff_state.material_inputs(root,source['job'],
                sources=inputs['sources'],base=input_policy['base'],source=owner_source)
        owner=compiler_owners[owner_key]
        for item in compiler['inputs']:
            original=execution_inputs.resolve_native_original(root,item['original'],compiler_job=owner)
            destination=public/item['alias']
            source=originals.material_path(root, original)
            entries.append(dict(kind='source',source=dict(original, source=str(source)),
                display=dict(path=destination.relative_to(root).as_posix(), size_bytes=original['size_bytes'])))
    paths.update((item['path'],'framework') for item in job['direct_refs'])
    paths.update((item['path'],'source' if item.get('kind') in {'scientific_original','stopped_experiment_original'} else 'framework')
        for item in history_inputs)
    # _validate_inputs verified these copies against the same original source
    # receipts. They remain scientific originals, never JSON display pages.
    for original in job.get('direct_originals',[]):
        parent=int(Path(original['path']).parts[2]);source=inputs['sources'][parent]
        raw=originals.resolve_ref(source['owner'],source['seal']['raw_ref'])
        reported=candidate_refs.public_science_fields(source['payload'],candidate_refs.for_job(job))
        name=str(Path(original['path']).parent/'scientific-original.json')
        if c.scientific_projection(reported,name)!=reported:
            paths[name]='source'
            input_rows[name]=dict(path=name,source=str(raw),size_bytes=original['size_bytes'])
    paths.update((item['path'],'source') for item in job['history'].get('execution_recovery_materials',[]))
    for name,kind in sorted(paths.items()):
        if omit_input(name):
            continue  # Control originals stay retained; no public inventory link.
        target=public/name
        if kind=='compiler_author':
            item=compiled[name]
            if 'code_version' in item['compiler']:
                entries.append(dict(kind=kind,source=item['binding']['compiler'],
                    display=dict(path=target.relative_to(root).as_posix()), material=item['material'],
                    compiler=item['binding']['compiler'], client_binding=item['binding'].get('client_binding'),
                    code_version=item['compiler']['code_version']))
            else:
                author=item['compiler']['author'];source=_check(root,author)
                entries.append(dict(kind=kind,source=_context_reference(root,source,author['size_bytes']),
                    display=dict(path=target.relative_to(root).as_posix(),size_bytes=author['size_bytes']),
                    material=item['material'],compiler=item['binding']['compiler'],client_binding=item['binding'].get('client_binding')))
            continue
        row=input_rows[name]
        bound=dict(row,source=row.get('source',str(work/name)))
        known=_creation_input(row,job,inputs=inputs)
        if known is None:
            known=_known_context_original(root,job,dict(source=bound),inputs=inputs)
        source=originals.material_path(root,bound) if known is None else known[0]
        original=dict(bound,source=str(source))
        if kind=='framework':
            reader=c.read_scientific_output if name in {row['path'] for row in job['direct_refs']} else c.read
            value=reader(source) if known is None else known[1]
            c.write(target,_context_projection(name,value,references,texts));target.chmod(0o400)
        entries.append(dict(kind=kind,source=original,display=(_ref(root,target) if kind=='framework' else
            dict(path=target.relative_to(root).as_posix(),size_bytes=row['size_bytes']))))
    science = (_science_facts(root, job['step'], terminal, context_entries=entries, context_directory=public)
        if terminal is not None else None)
    manifest=record/'author-science-context.json'
    c.write(manifest,dict(version=1,step=job['step'],directory=public.relative_to(root).as_posix(),
        candidate_references=references,entries=entries,
        omissions=[dict(category='Private control receipts and recovery bindings',
            scope='Original retained task',reason='Retained and verified privately; available scientific inputs are listed by the task.')]))
    manifest.chmod(0o400)
    return _ref(root,manifest), science


def _science_context_identity(facts):
    manifest, job = facts['manifest'], facts['job']
    if (manifest.get('version') != 1 or manifest.get('step') != job['step']
            or facts['directory'] != facts['manifest_path'].parent / 'author-science-context'):
        raise ValueError('Author scientific context has no exact retained task')


def load_science_context_facts(root, job, proof, *, input_policy=None):
    """Own this operation's context reads and exact-original acceptance.

    The returned values are local facts, not a reusable qualification or cache.
    Code exports remain with code_versions.materialize, which verifies their
    physical tree at its writer boundary.
    """
    root = Path(root)
    manifest_path = _check(root, proof)
    manifest = c.read(manifest_path)
    facts = dict(root=root, job=job, proof=proof, manifest_path=manifest_path, manifest=manifest,
        directory=root / manifest['directory'], entries=[])
    _science_context_identity(facts)
    input_policy, inputs = _load_context_inputs(root, job, input_policy=input_policy)
    facts['input_policy'] = input_policy
    facts['sources'] = inputs['sources']
    references, texts = _context_sources(root, job,
        source_facts=inputs['sources'],base=input_policy['base'],head=input_policy['head'])
    facts.update(references=references, texts=texts)
    if references != manifest['candidate_references']:
        raise ValueError('Author scientific references changed')
    experiment_config = None
    if any('code_version' in item and item['kind'] != 'compiler_author' for item in manifest['entries']):
        experiment_config = c.read(c.regular(root / 'native-evidence' / f'{job["step"]:03d}' / 'experiment-config.json'))
    for item in manifest['entries']:
        row = dict(item=item)
        if 'code_version' in item:
            display = root / item['display']['path']
            if (set(item['display']) != {'path'} or Path(item['display']['path']).is_absolute()
                    or '..' in Path(item['display']['path']).parts or not display.is_relative_to(facts['directory'])):
                raise ValueError('Author scientific display escaped its context')
            row.update(display=display, code_identity=_context_code(root, job, item,
                experiment_config=experiment_config))
        else:
            display = _declared_ref(root, item['display'])
            if not display.is_relative_to(facts['directory']):
                raise ValueError('Author scientific display escaped its context')
            known = _known_context_original(root, job, item, inputs=inputs)
            source = _context_source(root, item['source']) if known is None else known[0]
            row.update(source=source, display=display)
            if item['kind'] in {'source', 'compiler_author'}:
                row['same_original'] = ('source' in item['source']
                    or source.samefile(_check(root, item['display'])))
                if item['kind'] == 'compiler_author':
                    from . import execution_inputs
                    compiler = execution_inputs.verify_compilation(root, item['compiler'],
                        material=item['material'], client_binding=item['client_binding'])
                    row['compiler_source'] = _check(root, compiler['author'])
            else:
                display = _check(root, item['display'])
                name = display.relative_to(facts['directory']).as_posix()
                reader = (c.read_scientific_output if name in {row['path'] for row in job['direct_refs']}
                    else c.read)
                task_source=c.workspace(root,job['step'])/'science-task.json'
                row.update(source_value=(known[1] if known is not None else
                    inputs['task_view'] if item['kind']=='task' and source==task_source else
                    c.read(source) if item['kind'] == 'task' else reader(source)),
                    display_value=c.read(display), name=name)
        facts['entries'].append(row)
    validate_science_context_from_facts(facts)
    return facts


def validate_science_context_from_facts(facts):
    """Validate the loaded author view without reopening files or metadata."""
    _science_context_identity(facts)
    root, job, manifest = facts['root'], facts['job'], facts['manifest']
    directory, references, texts = facts['directory'], facts['references'], facts['texts']
    if references != manifest['candidate_references']:
        raise ValueError('Author scientific references changed')
    from . import candidate_refs
    for row in facts['entries']:
        item, display = row['item'], row['display']
        if 'code_version' in item:
            if (set(item['display']) != {'path'} or Path(item['display']['path']).is_absolute()
                    or '..' in Path(item['display']['path']).parts or not display.is_relative_to(directory)):
                raise ValueError('Author scientific display escaped its context')
            continue
        source = row['source']
        if not display.is_relative_to(directory):raise ValueError('Author scientific display escaped its context')
        if item['kind']=='compiler_author':
            if item['material'] not in job['direct_materials']:raise ValueError('Author compiler source is not a frozen input')
            if (row['compiler_source'] != source or not row['same_original']
                    or item['source']['size_bytes']!=item['display']['size_bytes']):
                raise ValueError('Author compiler scientific display changed')
        elif item['kind']=='source':
            if (item['source']['size_bytes']!=item['display']['size_bytes']
                    or not row['same_original']):
                raise ValueError('Author scientific original changed')
        else:
            expected=(candidate_refs.public_fields(row['source_value'],references) if item['kind']=='task' else
                _context_projection(row['name'],row['source_value'],references,texts))
            if row['display_value']!=expected:raise ValueError('Author scientific display differs from its exact original')
    return directory


def validate_science_context(root, job, proof):
    """Independent read/acceptance entry point for one retained author view."""
    return load_science_context_facts(root, job, proof)['directory']


def _original_reference(path):
    path=c.regular(Path(path))
    if path.resolve()!=path:raise ValueError('Author closeout requires exact original files')
    return c.record_ref(path), path.stat().st_size


def _control(root, reference):
    return dict(path=str(Path(root)/reference['path']))


def _ref(root, path, *, source=None):
    if source is not None:
        from . import originals
        proof=originals.original_ref(source,Path(path).relative_to(root).as_posix())
        return {key:proof[key] for key in ('path','size_bytes')}
    path=Path(path);digest,size=_original_reference(path)
    return dict(path=path.relative_to(root).as_posix(),size_bytes=size)


def _check(root, ref, *, source=None):
    path=root/ref['path']
    if Path(ref['path']).is_absolute() or '..' in Path(ref['path']).parts or _ref(root,path,source=source)!=ref:
        raise ValueError('Author closeout original changed')
    if source is not None:
        from . import originals
        return originals.resolve_ref(source,ref)
    return path


def _read_original(root, path, source):
    return c.read(_check(root,_ref(root,path,source=source),source=source))


def _optional_original(root, path, source):
    if source is None or not source.inherited:
        return path.exists()
    from . import originals
    relative = Path(path).relative_to(root).as_posix()
    if not source._index.get((originals.identity_key(source.origin_identity), relative)):
        return False
    originals.resolve_ref(source, dict(path=relative))
    return True



def _records(root, step):
    from . import experiments as e
    return e.Records(dict(record_dir=str(Path(root)/'host-runtime/experiment-control'/f'{step:03d}'/'records')))


def _calls(root, step):
    records=_records(root,step)
    directory=records.root/'calls'
    if not directory.is_dir() or directory.resolve()!=directory:
        raise ValueError('Author closeout requires retained managed experiments')
    return [_ref(root,p) for p in sorted(
        path for call in records.scientific_calls() for path in call.rglob('*')) if p.is_file()]


def _declared_ref(root, ref, expected=None):
    """Check a declared object address/hash without opening its result bytes."""
    if (not isinstance(ref,dict) or set(ref) != {'path','size_bytes'}
            or not isinstance(ref['path'],str) or Path(ref['path']).is_absolute() or '..' in Path(ref['path']).parts
            or type(ref['size_bytes']) is not int or ref['size_bytes'] < 0
):
        raise ValueError('Author closeout declared original identity changed')
    path = Path(root)/ref['path']
    if expected is not None and path != expected:
        raise ValueError('Author closeout declared original scope changed')
    return path


def _validate_original(root, value, *, source=None, accepted_job=None):
    """Validate permission objects and scope independently of execution results."""
    root=Path(root)
    if value.get('version')!=1 or value.get('context')!='new_context' or value.get('scope')!='author_closeout_only':
        raise ValueError('Explicit finite author closeout authorization required')
    step=value['step'];origin=root/'native-evidence'/f'{step:03d}'
    job_path=root/'jobs'/f'{step:03d}.json'
    _declared_ref(root,value['job'],job_path)
    path=_check(root,value['job'],source=source)
    job=c.read(path) if accepted_job is None else accepted_job
    if accepted_job is not None:
        settings_path=root/(job.get('configuration_revision') or {}).get('path','settings.json')
    elif source is None:
        settings_path=configuration_updates.settings_path(root,job)
    else:
        from . import originals
        originals.source_settings(source)
        settings_path=root/(job.get('configuration_revision') or {}).get('path','settings.json')
    expected=dict(settings=settings_path,
        original_intent=origin/'native-intent.json',original_outcome=origin/'native-outcome.json',
        original_usage=origin/'usage.json',original_experiment_config=origin/'experiment-config.json')
    for key,path in expected.items():
        _declared_ref(root,value[key],path)
        if key not in {'original_outcome','original_usage'}:_check(root,value[key],source=source)
    if type(step) is not int or job['step']!=step or job['role']!='W' or value['source_attempt']!=0:
        raise ValueError('Author closeout must retain the original stopped W')
    for ref in value['calls']:_declared_ref(root,ref)
    return value


def _require_original_facts(root, value):
    """Verify the exact stopped original and retained call tree, not a grant."""
    root=Path(root)
    for key in ('original_outcome','original_usage'):_check(root,value[key])
    old=c.read(root/value['original_outcome']['path'])
    if old.get('stop_reason')!='token_limit' or old.get('cleanup')!='observed_group_cleaned' or type(old.get('returncode')) is not int:
        raise ValueError('Author closeout original is not a cleaned token stop')
    if _calls(root,value['step'])!=value['calls']:
        raise ValueError('Author closeout cannot change or add managed calls')
    return value


def _require_original_science_for_job(root, value, *, job, input_policy):
    """Verify retained workspace inputs and completed call facts for a hydrated job."""
    if job.get('step')!=value['step']:
        raise ValueError('Author closeout accepted a different scientific task')
    return _load_context_inputs(Path(root),job,input_policy=input_policy), terminal_facts(root,value['step'],with_records=True)


def _author_task(root, step, *, job=None):
    from . import accepted_budget, handoff_state
    head=accepted_budget.read(root)
    retained=c.read_accepted_job(root,step,head=head)
    if job is not None and retained!=c.job_record(job):
        raise ValueError('Author closeout accepted a different scientific task')
    policy=dict(base=head.base,head=head,policy=c.settings_for_job(root,retained,base=head.base,head=head))
    if job is None:
        sources={}
        job,binding=handoff_state.material_input_facts(root,retained,sources=sources,base=head.base)
        policy.update(sources=sources,review_binding=binding)
    return job,policy


def _require_original_eligibility_for_job(root, value, *, job):
    """Compare the supplied job with one accepted original for this operation."""
    root=Path(root)
    job,policy=_author_task(root,value['step'],job=job)
    _validate_permit(root,value,source=None,accepted_job=job)
    _require_original_facts(root,value)
    _require_original_science_for_job(root,value,job=job,input_policy=policy)
    return value


def require_original_eligibility(root, value):
    """Require known retained science before creating a new author context."""
    return _require_original_eligibility_for_job(root,value,job=None)


def validate(root, value, *, source=None):
    """Validate old bytes or their exact explicitly authorized retained upgrade."""
    return _validate_permit(root,value,source=source,accepted_job=None)


def _validate_permit(root,value,*,source,accepted_job):
    root=Path(root)
    successor=successor_path(root,value['step'])
    if _optional_original(root,successor,source):
        # The successor verifier includes the complete original validation.
        _validate_successor(root,_read_original(root,successor,source),original=value,source=source,accepted_job=accepted_job)
    else:
        _validate_original(root,value,source=source,accepted_job=accepted_job)
    return value


def author_intent(intent):
    return isinstance(intent, dict) and (
        intent.get('continuation_kind') == 'author_closeout'
        or intent.get('author_closeout') is not None
    )


def _validate_verified_intent(root, job, intent, verified):
    """Purely bind one intent to its owner's accepted authorization facts.

    The producer already accepted the proof and original permit. Internal
    consumers compare those facts without reopening their original records.
    """
    proof,value,original=verified
    kind=intent.get('continuation_kind')
    if kind=='author_closeout':
        if intent.get('context_mode')!='new_context':
            raise ValueError('Author closeout accepted intent required')
    elif kind in {'automatic_recovery','reentry','repair'}:
        if intent.get('context_mode') not in {'same_session','new_context'}:
            raise ValueError('Author closeout accepted intent required')
    else:
        raise ValueError('Author closeout accepted intent required')
    if intent.get('author_closeout')!=proof:
        raise ValueError('Author closeout accepted intent required')
    scope=value.get('scope')
    attempt=intent.get('attempt')
    if type(attempt) is not int or attempt<1:
        raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
    if scope=='author_closeout_only':
        if value!=original:raise ValueError('Author closeout original permit changed')
        if kind=='author_closeout':
            if attempt!=1:raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        elif attempt<=1:
            raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        if 'author_closeout_facts' in intent:
            raise ValueError('Author closeout compact facts belong only to an explicit successor')
        expected_facts_attempt=None
    elif scope=='author_closeout_successor_only':
        if _declared_ref(root,proof)!=successor_path(root,job['step']):
            raise ValueError('Author successor changed its exact authorization')
        expected_facts_attempt=value.get('attempt')
        if type(expected_facts_attempt) is not int or expected_facts_attempt<2:
            raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        if kind=='author_closeout':
            if attempt!=expected_facts_attempt:
                raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        elif attempt<=expected_facts_attempt:
            raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        facts=intent.get('author_closeout_facts')
        expected=root/'native-evidence'/f'{job["step"]:03d}'/'continuations'/f'{expected_facts_attempt:03d}'/'author-closeout-facts.json'
        if not isinstance(facts,dict) or _declared_ref(root,facts)!=expected:
            raise ValueError('Author successor compact facts changed')
    else:raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
    if intent.get('worker_view_version') == 1:
        expected=(c.workspace(root,job['step'])/'work/author-closeout-science.json' if expected_facts_attempt is None else
            root/'native-evidence'/f'{job["step"]:03d}'/'continuations'/f'{expected_facts_attempt:03d}'/'author-closeout-science.json')
        facts=intent.get('author_closeout_science_facts')
        if not isinstance(facts,dict) or _declared_ref(root,facts)!=expected:
            raise ValueError('Author closeout scientific facts changed')
    if intent.get('author_context_version')==1:
        context=intent.get('author_closeout_science_context')
        if not isinstance(context,dict):raise ValueError('Author scientific context is missing')
        _declared_ref(root,context)
    if value['step']!=job['step'] or intent.get('task_ref')!=_control(root,original['job']):
        raise ValueError('Author closeout accepted a different scientific task')
    return value


def verify_intent(root, job, intent):
    """Read and return the verified exact author permission tuple once."""
    return _verify_intent(root,job,intent,None)


def _verify_intent(root,job,intent,accepted_job):
    root=Path(root);proof=intent.get('author_closeout');kind=intent.get('continuation_kind')
    if proof is None or kind not in {'author_closeout','automatic_recovery','reentry','repair'}:
        raise ValueError('Author closeout accepted intent required')
    if kind=='author_closeout' and intent.get('context_mode')!='new_context':
        raise ValueError('Author closeout accepted intent required')
    if kind!='author_closeout' and intent.get('context_mode') not in {'same_session','new_context'}:
        raise ValueError('Author closeout accepted intent required')
    value=c.read(_check(root,proof));scope=value.get('scope')
    if scope=='author_closeout_only':
        original=_validate_permit(root,value,source=None,accepted_job=accepted_job)
    elif scope=='author_closeout_successor_only':
        original=_validate_successor(root,value,original=None,source=None,accepted_job=accepted_job)
    else:raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
    verified=(proof,value,original)
    _validate_verified_intent(root,job,intent,verified)
    return verified


def validate_intent(root, job, intent):
    """Read the exact author permission without execution-result qualification."""
    return verify_intent(root, job, intent)[1]


def turn_start_budget(root, job, intent, *, permit):
    """Load the cumulative time/token baseline once for this scientific author turn."""
    turn_attempt = 1 if permit.get('scope') == 'author_closeout_only' else permit['attempt']
    turn_intent = intent if intent.get('attempt') == turn_attempt else c.read(c.regular(
        Path(root) / 'native-evidence' / f'{job["step"]:03d}' / 'continuations' / f'{turn_attempt:03d}' / 'native-intent.json'))
    anchor = turn_intent['budget_slice']
    return {field: anchor[field] for field in ('previous_seconds', 'previous_tokens')}


def turn_start_seconds(root, job, intent, *, permit):
    """Compatibility view of the active scientific author's cumulative time baseline."""
    return turn_start_budget(root, job, intent, permit=permit)['previous_seconds']


def load_intent_eligibility(root, job, intent, *, verified=None, input_policy=None):
    """Produce the original permit and accepted author view in this operation."""
    root=Path(root)
    if verified is None:
        if input_policy is None:
            job,input_policy=_author_task(root,job['step'],job=job)
        _,value,original=_verify_intent(root,job,intent,job)
        _require_original_facts(root,original)
        if value['scope']=='author_closeout_successor_only':
            _check_first_author_outcome(root,value)
    else:
        _,value,original=verified
        _validate_verified_intent(root,job,intent,verified)
    attempt=intent['attempt']
    if value['scope']=='author_closeout_successor_only':_check(root,intent['author_closeout_facts'])
    if intent.get('worker_view_version')==1:_check(root,intent['author_closeout_science_facts'])
    context_facts = (load_science_context_facts(root,job,intent['author_closeout_science_context'],
        input_policy=input_policy) if intent.get('author_context_version')==1 else None)
    if verified is None:
        # The context owner already accepted this task's retained inputs.
        if context_facts is None:
            _load_context_inputs(root, job, input_policy=input_policy)
        config_bytes=terminal_facts(root,job['step'],with_records=True)['config_bytes']
    else:
        config_bytes=_check(root,original['original_experiment_config']).read_bytes()
    projection=c.regular(root/'native-evidence'/f'{job["step"]:03d}'/'continuations'/f'{attempt:03d}'/'experiment-config.json')
    if projection.read_bytes()!=config_bytes:
        raise ValueError('Author closeout retained execution projection changed')
    return value, context_facts


def require_intent_eligibility(root, job, intent, *, verified=None):
    """Independent eligibility entry point retaining its original permit result."""
    return load_intent_eligibility(root, job, intent, verified=verified)[0]


def terminal_facts(root, step, *, with_records=False):
    """Verify retained transport facts without loading or querying an adapter."""
    from . import experiments as e
    root=Path(root);work=c.workspace(root,step);rows=[]
    config_bytes=c.regular(root/'native-evidence'/f'{step:03d}'/'experiment-config.json').read_bytes()
    config=json.loads(config_bytes)
    originals={}
    for directory in _records(root,step).scientific_calls():
        accepted=c.read(c.regular(directory/'accepted.json'))
        if not isinstance(accepted,dict) or 'debug_probe' in accepted:
            raise ValueError('Retained scientific call has a malformed accepted identity')
        observation=c.read(c.regular(directory/'execution-observation.json'))
        completed=c.read(c.regular(directory/'completed.json'))
        if (accepted.get('interface')!=config['execution_interface'] or accepted.get('scope')!=config['scope']
                or accepted.get('call_id')!=directory.name
                or observation.get('accepted')!=e.proof(directory/'accepted.json')
                or observation.get('completed')!=e.proof(directory/'completed.json')
                or observation.get('submission')!=e.proof(directory/'submission.json')):
            raise ValueError('Retained call belongs to another frozen execution interface')
        status=e.verify_observation(observation,lambda proof:Path(proof['path']),interface=accepted['interface'])
        if status not in {'known_success','known_failed'}:
            raise ValueError('Author closeout cannot recover unknown experiments')
        if with_records:
            originals[directory.name]=(accepted,completed,observation)
        rows.append(dict(call_id=directory.name,status=status,candidate_id=completed.get('candidate_id'),
            mechanism=accepted.get('mechanism_binding'),
            originals=directory.relative_to(work).as_posix() if directory.is_relative_to(work) else str(directory),
            qualification='Retained execution observations, not public audit qualification'))
    if not rows:raise ValueError('Author closeout has no completed experiments')
    facts=dict(version=1,scope='Preserved terminal experiment facts only; no backend query or new experiment',calls=rows)
    if with_records:
        return dict(facts=facts,config=config,config_bytes=config_bytes,originals=originals)
    return facts


def science_facts(root, step, *, context_entries=None, context_directory=None):
    """Scientific projection of freshly verified originals, never their directory index."""
    return _science_facts(root,step,terminal_facts(root,step,with_records=True),
        context_entries=context_entries,context_directory=context_directory)


def _science_facts(root, step, terminal, *, context_entries, context_directory):
    from . import experiments as e, originals
    facts=terminal['facts'];work=c.workspace(Path(root),step);calls=[]
    config=terminal['config']
    def expose(reference, logical):
        actual=originals.resolve_root_ref(root,reference)
        if context_entries is not None:
            context_entries.append(dict(kind='source',source=dict(reference,source=str(actual)),
                display=dict(path=(Path(context_directory)/logical).relative_to(root).as_posix(),
                    size_bytes=reference['size_bytes'])))
        return work/logical
    for row in facts['calls']:
        directory=work/row['originals']
        accepted,completed,observation=terminal['originals'][row['call_id']]
        mechanism=row['mechanism'] or {}
        source=None
        original=observation.get('scientific_source')
        if 'code_version' in accepted:
            version=accepted['code_version']
            if (observation.get('source_code_version') != version
                    or e._code_version_binding(config,accepted) != Path(root)):
                raise ValueError('Author scientific source lost its original code binding')
            logical=Path('work/retained-experiments')/row['call_id']/'code'
            if version['selection']=='file':logical=logical/version['entry']
            source=work/logical/(version['entry'] if version['selection']=='directory' else '')
            if context_entries is not None:
                context_entries.append(dict(kind='source',source=_ref(root,directory/'accepted.json'),
                    display=dict(path=(Path(context_directory)/logical).relative_to(root).as_posix()),
                    code_version=version))
        elif original is None and 'scientific_source' not in observation and config['execution_interface'].get('result_protocol')==e.LOCAL_RESULT_PROTOCOL:
            # Existing local source bytes already have a generic accepted binding.
            original=accepted['script']
        if original is not None and 'code_version' not in accepted:
            reference=original.get('source',original)
            if not isinstance(reference,dict):reference=original
            source=expose(reference,Path('work/retained-experiments')/row['call_id']/Path(reference['path']).name)
        value=dict(call_id=row['call_id'],candidate_id=row['candidate_id'],status=row['status'],
            mechanism={key:mechanism[key] for key in ('mechanism_ref',) if key in mechanism},
            source=source.relative_to(work).as_posix() if source is not None else None,
            source_status='retained_scientific_original' if source is not None else 'scientific_source_unavailable',
            result=e.scientific_result(config,accepted,completed,observation),
            outputs=[],qualification=row['qualification'])
        scientific=e.scientific_outputs(config,observation)
        for output in scientific:
            reference=next((item.get('source',item) for item in observation.get('scientific_outputs',[])
                if item.get('name')==output.name),None)
            if not isinstance(reference,dict):reference=dict(path=output.local_path,size_bytes=output.size_bytes)
            path=expose(reference,Path('work/retained-experiments')/row['call_id']/'outputs'/output.name)
            value['outputs'].append(dict(name=output.name,path=path.relative_to(work).as_posix()))
        if config['execution_interface'].get('result_protocol')==e.LOCAL_RESULT_PROTOCOL:
            names={item.name for item in scientific};logs=[]
            for output in e.scientific_outputs(config,observation,include_logs=True):
                if output.name in names:continue
                reference=next((item.get('source',item) for item in observation.get('scientific_outputs',[])
                    if item.get('name')==output.name),None)
                if not isinstance(reference,dict):reference=dict(path=output.local_path,size_bytes=output.size_bytes)
                path=expose(reference,Path('work/retained-experiments')/row['call_id']/'outputs'/output.name)
                logs.append(dict(stream=Path(output.name).stem,path=path.relative_to(work).as_posix()))
            if logs:
                value['logs_ref']=dict(note='Read stdout/stderr only as scientifically needed; known execution snapshot paths use scientific source names.',
                    streams=logs)
        calls.append(value)
    return dict(version=1,view='scientific facts from verified originals',scope=facts['scope'],calls=calls,
        qualifications=['Terminal execution is not scientific validity or public-audit qualification. No new experiment or backend query is authorized.'],
        omitted_details=[dict(category='Control receipts and machine identity bindings',scope='Retained calls',
            reason='Verified and retained privately; unnecessary for scientific interpretation.'),
            dict(category='Uncollected original outputs',scope='Only verified retained result assets are provided',
            reason='Not provided by this view; complete original-byte reproduction may require additional retained material.')])


def _publish_author_intent(root, step, prior_record, record, intent, *, prior_outcome=None):
    from . import accepted_budget
    if not (root / accepted_budget.HEAD).exists():
        c.write(record / 'native-intent.json', intent)
        return
    base = c.settings(root)
    head = accepted_budget.load(root, base=base)
    current = head['current_native']
    if current is not None:
        if current['step'] != step or current['record'] != prior_record.relative_to(root).as_posix():
            raise ValueError('Another accepted native attempt remains open')
        prior_meter = c.read(c.regular(prior_record / 'usage.json')) if (prior_record / 'usage.json').exists() else None
        outcome = prior_outcome if prior_outcome is not None else c.native_outcome(prior_record)
        accepted_budget.accept_terminal_from_base(
            root, step, prior_record, base=base,
            meter=prior_meter,
            unknown=prior_meter is None or step in outcome.get('usage', {}).get('unknown_steps', []),
            metering=outcome.get('metering'),
        )
    accepted_budget.accept_native(root, step, record, intent)


def start(root, step, *, max_tokens, max_seconds, authorization_note, wait_fn=None):
    from . import budget, execution, native, profiles, runtime
    root=Path(root)
    job,input_policy=_author_task(root,step)
    settings=input_policy['policy']
    c.require_task_view_version(job)
    origin=execution.origin(root,step)
    if (type(max_tokens) is not int or max_tokens<=0 or type(max_seconds) not in (int,float)
            or not 0<max_seconds<float('inf') or not authorization_note.strip()):
        raise ValueError('Finite explicit author closeout budget and authorization required')
    if (origin/'result-identity.json').exists() or (origin/'continuations').exists():
        raise ValueError('Author closeout is single-use; preserve its original attempt')
    if any(p.name>f'{step:03d}.json' for p in (root/'jobs').glob('*.json')):
        raise ValueError('Author closeout cannot replace a scientific successor')
    if (root/'pause.request').exists() or budget.closeout_state(root)['begin'] is not None or budget.execution_blocked(root):
        raise ValueError('Author closeout requires stopped original execution and no closeout or pause')
    old=c.read(c.regular(origin/'native-outcome.json'))
    if old.get('stop_reason')!='token_limit' or old.get('cleanup')!='observed_group_cleaned':
        raise ValueError('Only an original cleaned token-limit W is eligible')
    binding=c.record_ref(root/'jobs'/f'{step:03d}.json')
    for name in ('runner-process.json','native-process.json'):
        process=c.read(c.regular(origin/name))
        if process.get('task_ref')!=binding or process.get('boot_id')!=budget.clock_stamp()['boot_id'] or runtime.process_matches(process,binding):
            raise ValueError('Original author writer is live or its identity is unavailable')
    meter=native.usage(root);limits=budget.snapshot(root)
    reserve=budget.delivery_reserve(settings) or dict(tokens=0,seconds=0,steps=0)
    if (budget_limits.reached(budget_limits.remaining(limits['max_tokens'],meter.get('accounted_tokens',meter['observed_tokens'])),reserve['tokens'])
            or limits['seconds_remaining'] is not None and limits['seconds_remaining']<max_seconds+reserve['seconds']
            or budget.effective_max_steps(root)-budget.used_steps(root)<1+reserve['steps']):
        raise ValueError('Finite author closeout and delivery reserve exceed remaining authorization')
    terminal=terminal_facts(root,step,with_records=True)
    if job['step']!=step or job['role']!='W' or type(old.get('returncode')) is not int:
        raise ValueError('Author closeout must retain the original stopped W')
    context_inputs=_load_context_inputs(root,job,input_policy=input_policy)
    permit=dict(version=1,scope='author_closeout_only',context='new_context',step=step,source_attempt=0,
        max_tokens=max_tokens,max_seconds=max_seconds,authorization_note=authorization_note.strip(),
        job=_ref(root,root/'jobs'/f'{step:03d}.json'),settings=_ref(root,configuration_updates.settings_path(root, job)),
        original_intent=_ref(root,origin/'native-intent.json'),original_outcome=_ref(root,origin/'native-outcome.json'),
        original_usage=_ref(root,origin/'usage.json'),
        original_experiment_config=_ref(root,origin/'experiment-config.json'),calls=_calls(root,step))
    path=root/'host-recovery/author-closeout'/f'{step:03d}.json'
    if path.exists() or successor_path(root,step).exists():
        raise ValueError('Original author closeout authorization already exists; no automatic replay')
    c.write(path,permit);path.chmod(0o400)
    facts_path=origin/'author-closeout-original-facts.json'
    if facts_path.exists():raise ValueError('Original terminal facts already exist; inspect without replay')
    c.write(facts_path,terminal['facts']);facts_path.chmod(0o400)
    science_path=c.workspace(root,step)/'work/author-closeout-science.json'
    tokens,seconds=budget._attempt_consumption(root,job,[origin])
    budget.transition(root,'advance','explicit_author_closeout')
    limits=budget.snapshot(root)
    anchor=dict(task_ref=binding,role='W',boot_id=budget.clock_stamp()['boot_id'],advance_seconds=limits['advance_seconds'],
        limits=budget.node_limits(root,job),shared_limits={key:limits[key] for key in ('max_tokens','max_seconds')},
        previous_tokens=tokens,previous_seconds=seconds)
    context_record=root/'host-recovery/author-context'/f'{step:03d}/001'
    context_record.mkdir(parents=True)
    context,science=_write_science_context(root,job,context_record,terminal=terminal,context_inputs=context_inputs)
    c.write(science_path,science);science_path.chmod(0o400)
    record=origin/'continuations/001';record.mkdir(parents=True)
    projection=record/'experiment-config.json'
    projection.write_bytes(terminal['config_bytes'])
    projection.chmod(0o400)
    intent=dict(step=step,attempt=1,continuation_kind='author_closeout',context_mode='new_context',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        task_ref=binding,root_intent_ref=c.record_ref(origin/'native-intent.json'),previous=execution.proof(origin),
        budget_slice=anchor,author_closeout=_ref(root,path),
        worker_view_version=1,author_closeout_science_facts=_ref(root,science_path),
        author_context_version=1,author_closeout_science_context=context,
        native_home=str(root/'native-homes'/f'{step:03d}'/'context-001'),**profiles.binding(settings,job))
    _publish_author_intent(root,step,origin,record,intent,prior_outcome=old)
    runtime.start(root,step,1)
    result=(native.wait_native if wait_fn is None else wait_fn)(root,step)
    validate(root,permit)
    return result


def successor_path(root, step):
    return Path(root)/'host-recovery/author-closeout'/f'{step:03d}-successor.json'


def validate_successor(root, value, *, original=None, source=None):
    """Pure exact-original checks, never usage/records/snapshot or a new grant."""
    _validate_successor(root,value,original=original,source=source,accepted_job=None)
    return value


def _validate_successor(root,value,*,original,source,accepted_job):
    root=Path(root)
    source_attempt=value.get('source_attempt')
    attempt=value.get('attempt')
    if (value.get('version')!=1 or value.get('scope')!='author_closeout_successor_only'
            or type(source_attempt) is not int or source_attempt<1
            or type(attempt) is not int or attempt!=source_attempt+1
            or value.get('context')!='new_context' or type(value.get('step')) is not int
            or type(value.get('max_tokens')) is not int or value['max_tokens']<=0
            or type(value.get('max_seconds')) not in (int,float) or not 0<value['max_seconds']<float('inf')
            or any(not isinstance(value.get(key),str) or not value[key].strip()
                   for key in ('authorization_note','authorization_statement'))):
        raise ValueError('One explicit finite author successor authorization required')
    step=value['step'];permit=root/'host-recovery/author-closeout'/f'{step:03d}.json'
    if _declared_ref(root,value['original_permit'])!=permit:
        raise ValueError('Author successor changed its original permit')
    old=c.read(_check(root,value['original_permit'],source=source))
    if old.get('step')!=step:raise ValueError('Author successor original step changed')
    if original is not None and old!=original:raise ValueError('Author successor original permit changed')
    _validate_original(root,old,source=source,accepted_job=accepted_job)
    prior=root/'native-evidence'/f'{step:03d}'/'continuations'/f'{source_attempt:03d}'
    if set(value.get('source_originals',{}))!={'native-intent.json','native-outcome.json','usage.json','usage-observation.json','native.jsonl','runner-process.json','native-process.json'}:
        raise ValueError('Author successor needs the exact stopped source originals')
    for name,ref in value['source_originals'].items():
        if _declared_ref(root,ref)!=prior/name:raise ValueError('Author successor source original changed')
    intent=c.read(_check(root,value['source_originals']['native-intent.json'],source=source))
    kind=intent.get('continuation_kind')
    valid_context=(intent.get('context_mode')=='new_context' if kind=='author_closeout'
        else intent.get('context_mode') in {'same_session','new_context'}
        if kind in {'automatic_recovery','reentry','repair'} else False)
    if (intent.get('attempt')!=source_attempt or not author_intent(intent)
            or not valid_context
            or intent.get('root_intent_ref')!=_control(root,old['original_intent'])
            or intent.get('author_closeout')!=value['original_permit']
            or intent.get('task_ref')!=_control(root,old['job'])):
        raise ValueError('Author successor source intent identity changed')
    return old


def _require_successor_identity_checks(root, value, *, job):
    """Verify successor permit, original facts, and cleaned first-author receipts."""
    root=Path(root)
    old=_validate_successor(root,value,original=None,source=None,accepted_job=job)
    _require_original_facts(root,old)
    _check_first_author_outcome(root,value)
    return value, old


def _check_first_author_outcome(root,value):
    prior=root/'native-evidence'/f'{value["step"]:03d}'/'continuations'/f'{value["source_attempt"]:03d}'
    for name,ref in value['source_originals'].items():
        if _check(root,ref)!=prior/name:raise ValueError('Author successor source original changed')
    intent=c.read(prior/'native-intent.json');outcome=c.read(prior/'native-outcome.json')
    if (outcome.get('stop_reason')!='author_closeout_wall_limit'
            or outcome.get('cleanup')!='observed_group_cleaned' or type(outcome.get('returncode')) is not int):
        raise ValueError('Author successor requires the exact cleaned first author finite time stop')
    for name in ('runner-process.json','native-process.json'):
        process=c.read(prior/name)
        if (_control(root,value['source_originals'][name])!=outcome.get('execution_processes',{}).get(name)
                or process.get('task_ref')!=_control(root,value['source_originals']['native-intent.json'])
                or process.get('boot_id') is None or process.get('boot_id')!=intent.get('budget_slice',{}).get('boot_id')):
            raise ValueError('Author successor source process identity changed')


def _require_successor_eligibility_for_job(root, value, *, job):
    """Consume already-loaded hydrated job; never reread jobs/."""
    job,policy=_author_task(Path(root),value['step'],job=job)
    value,_=_require_successor_identity_checks(root,value,job=job)
    return _require_original_science_for_job(root,value,job=job,input_policy=policy)


def require_successor_eligibility(root, value):
    """Verify original results and the cleaned first author before a new turn."""
    _require_successor_eligibility_for_job(root,value,job=None)
    return value


def _successor_facts(root, step, terminal):
    facts=terminal['facts']
    # Exact call identities and original entry points only. Ranking, metrics,
    # mechanism interpretation and efficacy remain the scientific author's work.
    calls=[];work=c.workspace(root,step)
    for row in facts['calls']:
        directory=work/row['originals']
        accepted,completed,_=terminal['originals'][row['call_id']]
        calls.append(dict(call_id=row['call_id'],status=row['status'],candidate_id=row['candidate_id'],
            originals=row['originals'],backend_run_id=c.read(directory/'submission.json').get('external_run_id'),
            source_ref=accepted.get('script'),
            artifacts=[{key:item[key] for key in ('size_bytes',)} for item in completed.get('outputs',[])]))
    return dict(version=1,scope=facts['scope'],call_count=len(calls),omitted_calls=0,calls=calls,
        ordering='Rows are listed by call directory, not scientific chronology. backend_run_id is copied from the retained submission binding; null means unavailable. Infer no last-eight ordering from this list.',
        detailed_facts=(str(Path(root)/'native-evidence'/f'{step:03d}'/'author-closeout-original-facts.json')
            if (Path(root)/'native-evidence'/f'{step:03d}'/'author-closeout-original-facts.json').exists()
            else 'work/author-closeout-facts.json'),
        omitted_details=['Reported metrics, evaluation keys, mechanism bindings and full proofs remain in the exact per-call originals. No scientific ranking or distinct-approach verdict is supplied.'],
        qualifications=['Terminal execution is not public-audit qualification; audit remains unknown. No new experiment or backend query is authorized.'])


def start_successor(root, step, *, max_tokens, max_seconds, authorization_note,
                    authorization_statement, wait_fn=None):
    """One new operator action, never an automatic retry or a resume-policy edit."""
    from . import budget,execution,native,profiles,runtime
    root=Path(root);origin=execution.origin(root,step)
    if (type(max_tokens) is not int or max_tokens<=0 or type(max_seconds) not in (int,float)
            or not 0<max_seconds<float('inf') or any(not isinstance(text,str) or not text.strip()
                for text in (authorization_note,authorization_statement))):
        raise ValueError('Finite author successor budget and original authorization are required')
    path=successor_path(root,step)
    job=None
    if path.exists():
        permit=validate_successor(root,c.read(c.regular(path)))
        if (permit['max_tokens']!=max_tokens or permit['max_seconds']!=max_seconds
                or permit['authorization_note']!=authorization_note.strip()
                or permit['authorization_statement']!=authorization_statement.strip()):
            raise ValueError('Original author successor authorization cannot be replaced')
    else:
        paths=execution.records(root,step)
        if len(paths)<2:
            raise ValueError('Author successor requires exactly the original and first author attempts')
        source_attempt=len(paths)-1;attempt=len(paths)
        if (origin/'result-identity.json').exists() or (origin/'continuations'/f'{attempt:03d}').exists():
            raise ValueError('Author successor cannot replace an accepted or sealed author')
        permit=dict(version=1,scope='author_closeout_successor_only',context='new_context',step=step,
            source_attempt=source_attempt,attempt=attempt,max_tokens=max_tokens,max_seconds=max_seconds,
            authorization_note=authorization_note.strip(),authorization_statement=authorization_statement.strip(),
            original_permit=_ref(root,root/'host-recovery/author-closeout'/f'{step:03d}.json'),
            source_originals={name:_ref(root,origin/'continuations'/f'{source_attempt:03d}'/name) for name in
                ('native-intent.json','native-outcome.json','usage.json','usage-observation.json','native.jsonl','runner-process.json','native-process.json')})
        validate_successor(root,permit)
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
        c.require_task_view_version(job)
        # Publishing an authorization is not dispatch.
        c.write(path,permit);path.chmod(0o400)
    paths=execution.records(root,step)
    attempt=permit['attempt']
    wait=native.wait_native if wait_fn is None else wait_fn
    if len(paths)>=attempt+1:return wait(root,step)  # Collect exact accepted turn 2, never create a third turn.
    if len(paths)!=attempt:raise ValueError('Author successor requires exactly the original and first author attempts')
    if job is None:
        job=c.read_job(root/'jobs'/f'{step:03d}.json')
    c.require_task_view_version(job)
    settings=configuration_updates.for_step(root, step)
    if ((origin/'result-identity.json').exists() or (root/'pause.request').exists()
            or budget.closeout_state(root)['begin'] is not None
            or any(p.name>f'{step:03d}.json' for p in (root/'jobs').glob('*.json'))):
        raise ValueError('Author successor cannot replace a seal, pause, closeout or scientific successor')
    binding=c.record_ref(root/'jobs'/f'{step:03d}.json');prior=paths[-1]
    previous_binding=c.record_ref(prior/'native-intent.json')
    for name in ('runner-process.json','native-process.json'):
        process=c.read(c.regular(prior/name))
        if (process.get('task_ref')!=previous_binding or process.get('boot_id')!=budget.clock_stamp()['boot_id']
                or runtime.process_matches(process,previous_binding)):
            raise ValueError('Original author writer is live or its identity is unavailable')
    if budget.execution_blocked(root):raise ValueError('Author successor requires stopped original execution')
    meter=native.usage(root);limits=budget.snapshot(root)
    reserve=budget.delivery_reserve(settings) or dict(tokens=0,seconds=0,steps=0)
    if (budget_limits.reached(budget_limits.remaining(limits['max_tokens'],meter.get('accounted_tokens',meter['observed_tokens'])),reserve['tokens'])
            or limits['seconds_remaining'] is not None and limits['seconds_remaining']<max_seconds+reserve['seconds']
            or budget.effective_max_steps(root)-budget.used_steps(root)<1+reserve['steps']):
        raise ValueError('Finite author successor and delivery reserve exceed remaining authorization')
    context_inputs,terminal=_require_successor_eligibility_for_job(root,permit,job=job)
    facts=_successor_facts(root,step,terminal)
    tokens,seconds=budget._attempt_consumption(root,job,paths)
    budget.transition(root,'advance','explicit_author_closeout_successor')
    limits=budget.snapshot(root)
    anchor=dict(task_ref=binding,role='W',boot_id=budget.clock_stamp()['boot_id'],advance_seconds=limits['advance_seconds'],
        limits=budget.node_limits(root,job),shared_limits={key:limits[key] for key in ('max_tokens','max_seconds')},
        previous_tokens=tokens,previous_seconds=seconds)
    context_record=root/'host-recovery/author-context'/f'{step:03d}/{attempt:03d}'
    context_record.mkdir(parents=True)
    context,science=_write_science_context(root,job,context_record,terminal=terminal,context_inputs=context_inputs)
    record=origin/'continuations'/f'{attempt:03d}';record.mkdir()
    projection=record/'experiment-config.json'
    projection.write_bytes(terminal['config_bytes'])
    projection.chmod(0o400)
    c.write(record/'author-closeout-facts.json',facts);(record/'author-closeout-facts.json').chmod(0o400)
    science_path=record/'author-closeout-science.json'
    c.write(science_path,science);science_path.chmod(0o400)
    intent=dict(step=step,attempt=attempt,continuation_kind='author_closeout',context_mode='new_context',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        task_ref=binding,root_intent_ref=c.record_ref(origin/'native-intent.json'),previous=execution.proof(prior),
        budget_slice=anchor,author_closeout=_ref(root,path),author_closeout_facts=_ref(root,record/'author-closeout-facts.json'),
        worker_view_version=1,author_closeout_science_facts=_ref(root,science_path),
        author_context_version=1,author_closeout_science_context=context,
        native_home=str(root/'native-homes'/f'{step:03d}'/f'context-{attempt:03d}'),**profiles.binding(settings,job))
    _publish_author_intent(root,step,prior,record,intent)
    runtime.start(root,step,attempt)
    result=wait(root,step)
    validate_successor(root,permit)
    return result
