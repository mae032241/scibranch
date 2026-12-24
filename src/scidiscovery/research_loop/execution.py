"""One immutable execution-reference seam for initial and continued native work."""
from pathlib import Path

from . import configuration_updates
from . import contracts as c


def origin(root, step):
    return c.host_record(c.workspace(root, step))


def proof(record):
    names = ['native-intent.json', 'native-outcome.json', 'usage.json']
    if not (record / 'native-outcome.json').exists() and (record / 'interruption.json').exists():
        names = ['native-intent.json', 'interruption.json', 'runner-process.json',
                 'native-process.json', 'usage.json']
    if (record / 'checkpoint.json').exists():
        names.append('checkpoint.json')
    if (record / 'stage-end.json').exists():
        names.append('stage-end.json')
    return {name: c.record_ref(c.regular(record / name)) for name in names
            if name != 'usage.json' or (record/name).exists()}


def _skill_intent(root, step, intent):
    base = c.settings(Path(root))
    job = c.read(c.regular(Path(root) / 'jobs' / f'{step:03d}.json'))
    policy = configuration_updates.for_step(root, step)
    return _skill_intent_for_job(job, intent, base=base, policy=policy)


def _skill_intent_for_job(job, intent, *, base, policy):
    if ((intent.get('automatic_recovery') or {}).get('format_fallback') is not None
            and intent.get('continuation_kind') != 'automatic_recovery'):
        raise ValueError('Native format fallback requires a validated recovery intent')
    if 'skill_binding' not in intent and base.get('skills') is None:
        return
    if policy.get('skills') is not None or 'skill_binding' in intent:
        from . import profiles
        profiles.validate_intent(policy, job, intent)


def accepted_intents(root, step):
    """Enumerate accepted identities without traversing their execution results."""
    from . import accepted_budget
    root = Path(root)
    base = c.settings(root)
    head = accepted_budget.load(root, base=base)
    job = c.read(c.regular(root/'jobs'/f'{step:03d}.json'))
    policy = c.settings_for_job(root, job, base=base, head=head)
    yield from accepted_intents_from_facts(root, step, job=job, base=base,
        policy=policy, head=head, task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'))


def accepted_intents_from_facts(root, step, *, job, base, policy, head, task_ref):
    for path,row in accepted_attempts_from_facts(root,step,job=job,base=base,policy=policy,head=head,task_ref=task_ref):
        yield path,row['intent']


def accepted_attempts_from_facts(root, step, *, job, base, policy, head, task_ref):
    """Read each accepted attempt row and verify its original intent once."""
    root = Path(root)
    first = origin(root,step)
    task = task_ref
    previous = None
    previous_intent = None
    if (first/'native-intent.json').exists():
        from . import accepted_budget
        accepted_row = accepted_budget.native_attempt(root,step,first,head=head)
        if accepted_row is None:
            raise ValueError('Original native intent has not been accepted')
        value = c.read(c.regular(first/'native-intent.json'))
        if not isinstance(value, dict):
            raise ValueError('Original accepted native intent must be an object')
        if value != accepted_row['intent']:
            raise ValueError('Accepted native original intent changed')
        _skill_intent_for_job(job, value, base=base, policy=policy)
        if (value.get('task_ref') != task or 'attempt' in value
                or 'step' in value and (type(value['step']) is not int or value['step'] != step)):
            raise ValueError('Original accepted native intent identity changed')
        from . import author_closeout
        if author_closeout.author_intent(value):
            raise ValueError('Original native intent cannot acquire author closeout scope')
        previous = first
        previous_intent = value
        yield first,accepted_row
    directory = first/'continuations'
    if not directory.exists():return
    if directory.resolve() != directory:raise ValueError('Native continuation directory changed')
    accepted = 0
    for number,path in enumerate(sorted(directory.iterdir()),1):
        if path.name != f'{number:03d}' or path.resolve() != path or not path.is_dir():
            raise ValueError('Accepted native continuation namespace changed')
        file = path/'native-intent.json'
        if not file.exists():
            if any(path.iterdir()):raise ValueError('Unaccepted continuation has unexpected execution facts')
            continue
        from . import accepted_budget
        accepted_row = accepted_budget.native_attempt(root,step,path,head=head)
        if accepted_row is None:
            raise ValueError('Original native intent has not been accepted')
        value = c.read(c.regular(file))
        if not isinstance(value, dict):
            raise ValueError('Accepted native continuation intent must be an object')
        if value != accepted_row['intent']:
            raise ValueError('Accepted native original intent changed')
        _skill_intent_for_job(job, value, base=base, policy=policy)
        if (previous is None or number != accepted+1 or type(value.get('attempt')) is not int
                or value['attempt'] != number or value.get('task_ref') != task
                or 'step' in value and (type(value['step']) is not int or value['step'] != step)
                or value.get('root_intent_ref') != dict(path=str(first/'native-intent.json'))
                or (value.get('previous') or {}).get('native-intent.json') != dict(path=str(previous/'native-intent.json'))):
            raise ValueError('Accepted native continuation identity changed')
        from . import author_closeout, continuation
        if value.get('continuation_kind') != 'author_closeout':
            if author_closeout.author_intent(previous_intent):
                expected_source = previous_intent.get('scope_source_ref') or dict(
                    path=str(previous/'native-intent.json'))
                if (any(value.get(key) != previous_intent.get(key)
                        for key in continuation._AUTHOR_SCOPE_FIELDS)
                        or value.get('scope_source_ref') != expected_source):
                    raise ValueError('Accepted native continuation changed its exact author closeout scope')
            elif author_closeout.author_intent(value):
                raise ValueError('Accepted native continuation cannot acquire author closeout scope')
        accepted += 1
        previous = path
        previous_intent = value
        yield path,accepted_row


def records(root, step):
    """Read accepted attempt identities; acceptance does not recur on a read."""
    first=origin(root,step)
    accepted=[path for path,_ in accepted_intents(root,step)]
    return accepted or [first]


def validate_records(root, step):
    """Full original-chain acceptance, owned by current inventory admission."""
    root = Path(root)
    first = origin(root, step)
    result = [first]
    directory = first / 'continuations'
    if (first / 'native-intent.json').exists():
        _skill_intent(root, step, c.read(c.regular(first / 'native-intent.json')))
    if not directory.exists():return result
    if directory.resolve() != directory:raise ValueError('Native continuation directory changed')
    job = c.read_job(root / 'jobs' / f'{step:03d}.json')
    from . import backends
    raw_settings = configuration_updates.for_step(root, step)
    settings = backends.role_settings(raw_settings, job=job)
    repair_limit = (settings.get('resume_policy') or {}).get('max_attempts', 0)
    automatic = (settings.get('resume_policy') or {}).get('automatic_recovery')
    if automatic is not None:
        from . import native_recovery
        automatic = native_recovery.policy(automatic)
    automatic_limit = automatic['max_continues'] + automatic['max_retries'] if automatic and automatic['enabled'] else 0
    from . import checkpoint
    fragments = checkpoint.enabled(root, job)
    from . import continuation
    wakes = (job['role']=='W' and not job.get('formal_review') and not job.get('final_only')
        and not job.get('final_report') and job.get('purpose')!='closeout'
        and continuation.wake_allowed(settings.get('resume_policy')))
    from . import budget
    from . import author_closeout
    author_permit=root/'host-recovery/author-closeout'/f'{step:03d}.json'
    successor=author_closeout.successor_path(root,step)
    max_author_turns=2 if successor.exists() else int(author_permit.exists())
    limit = budget.historical_step_limit(root) - 1 if fragments or wakes else (repair_limit + max_author_turns)
    limit += automatic_limit
    # Reattaching an interrupted author does not spend a scientific retry.
    retained_continuations=[c.read(c.regular(path/'native-intent.json'))
        for path in directory.iterdir() if path.is_dir() and (path/'native-intent.json').exists()]
    limit += sum(item.get('continuation_kind') in {'reentry','technical_restart'}
        for item in retained_continuations)
    operator_count=sum(item.get('continuation_kind') == 'operator_resume' for item in retained_continuations)
    if operator_count >= budget.historical_step_limit(root):
        raise ValueError('Operator continuations exceed their shared finite steps')
    limit += operator_count
    if sum(item.get('continuation_kind') == 'technical_restart' for item in retained_continuations) >= budget.historical_step_limit(root):
        raise ValueError('Technical restart attempts exceed their shared finite steps')
    verified_authors=None
    if successor.exists():
        successor_ref=author_closeout._ref(root,successor)
        value=c.read(author_closeout._check(root,successor_ref))
        author_closeout._require_successor_eligibility_for_job(root,value,job=job)
        original=c.read(author_closeout._check(root,value['original_permit']))
        # One full validation per invocation; each intent still checks its exact
        # accepted proof, job, compact facts and retained execution projection.
        verified_authors={'author_closeout_only':(value['original_permit'],original,original),
            'author_closeout_successor_only':(successor_ref,value,original)}
        limit=max(limit,2)  # Only the exact operator-authorized author successor.
    elif author_permit.exists():
        original=c.read(c.regular(author_permit))
        author_closeout._require_original_eligibility_for_job(root,original,job=job)
        verified_authors={'author_closeout_only':(author_closeout._ref(root,author_permit),original,original)}
    repairs = 0
    author_turns = 0
    task = c.record_ref(c.regular(root / 'jobs' / f'{step:03d}.json'))
    original_intent = c.read(c.regular(first / 'native-intent.json'))
    if original_intent.get('task_ref') != task:
        raise ValueError('Original native task identity changed')
    if (original_intent.get('budget_slice') or {}).get('final_return') is not None:
        budget.final_a_return(root, job, original_intent)
    result_intents = [original_intent]
    final_boundary_loaded = False
    final_barrier_val = None
    closeout_begin_val = None

    def _boundary_for(source_intent):
        nonlocal final_boundary_loaded, final_barrier_val, closeout_begin_val
        if not final_boundary_loaded:
            from . import accepted_budget
            has_ledger = (root / accepted_budget.HEAD).exists() or (root / 'settings.json').exists()
            final_barrier_val = (budget.final_a_barrier(root)
                if has_ledger or getattr(budget.final_a_barrier, '__module__', None) != budget.__name__ else None)
            closeout_begin_val = (budget.closeout_state(root)['begin']
                if has_ledger or getattr(budget.closeout_state, '__module__', None) != budget.__name__ else None)
            final_boundary_loaded = True
        return continuation._final_boundary_same_scope(root, step, job, source_intent,
            final_barrier=final_barrier_val, closeout_begin=closeout_begin_val)

    for number, path in enumerate(sorted(directory.iterdir()), 1):
        if path.name != f'{number:03d}' or path.resolve() != path or not path.is_dir() or number > limit:
            raise ValueError('Native continuation identity or sequence changed')
        if not (path / 'native-intent.json').exists():
            if any(path.iterdir()):raise ValueError('Unaccepted continuation has unexpected execution facts')
            continue
        intent = c.read(c.regular(path / 'native-intent.json'))
        _skill_intent(root, step, intent)
        output_repair=intent.get('continuation_kind')=='repair' and isinstance(intent.get('output_repair'),dict) and 'work_repair' not in intent
        auto_retry=intent.get('continuation_kind')=='automatic_recovery' and 'work_repair' not in intent
        reentry_allowed=intent.get('continuation_kind')=='reentry' and 'work_repair' not in intent
        if (original_intent.get('budget_slice') or {}).get('final_return') is not None and not (reentry_allowed or output_repair or auto_retry):
            raise ValueError('Final A return cannot acquire another native attempt')
        if (output_repair or auto_retry or reentry_allowed) and (original_intent.get('budget_slice') or {}).get('final_return') is not None and (intent.get('budget_slice') or {}).get('final_return') != original_intent['budget_slice']['final_return']:
            raise ValueError('Final A output repair must retain its original completion authorization')
        if (intent.get('budget_slice') or {}).get('final_return') is not None:
            budget.final_a_return(root, job, intent)
        if (number != len(result) or intent.get('attempt') != number or intent.get('task_ref') != task
                or intent.get('previous') != proof(result[-1])
                or intent.get('root_intent_ref') != c.record_ref(c.regular(first / 'native-intent.json'))):
            raise ValueError('Native continuation chain changed')
        kind = intent.get('continuation_kind', 'repair')
        from . import continuation
        wake_authorized = kind == 'execution_wake' and continuation.wake_allowed(settings.get('resume_policy'))
        if kind == 'execution_wake' and not wake_authorized:
            raise ValueError('Execution wake differs from its frozen authorization')
        if ((settings.get('resume_policy') or {}).get('output_only') and kind in {'repair','fragment','execution_wake'}
                and not output_repair and not wake_authorized and not (kind == 'fragment' and fragments)):
            raise ValueError('Output-only policy cannot authorize scientific continuation')
        if kind not in {'repair', 'fragment', 'execution_wake','author_closeout','reentry','automatic_recovery','technical_restart','operator_resume'} or kind == 'fragment' and not fragments:
            raise ValueError('Native continuation kind differs from its frozen policy')
        selected_verified=(next((entry for entry in verified_authors.values()
            if entry[0]==intent.get('author_closeout')),None)
            if verified_authors is not None and author_closeout.author_intent(intent) else None)
        if kind == 'operator_resume':
            prior=result[-1]
            accepted_intent=None
            if intent.get('context_mode')=='new_context' and 'science_resume' not in intent:
                from . import accepted_budget
                accepted=accepted_budget.native_attempt(root,step,path)
                if accepted is None:raise ValueError('Operator continuation has no accepted budget original')
                accepted_intent=accepted['intent']
            continuation.validate_operator_resume(root,step,intent,prior,
                source=result_intents[-1],
                outcome=c.read(c.regular(prior/'native-outcome.json')),
                interrupt=c.read(c.regular(prior/'interrupt.request')),
                saved_checkpoint=(continuation.stopped_checkpoint(prior)
                    if intent.get('context_mode')=='new_context' else None),
                accepted_intent=accepted_intent,policy=settings.get('resume_policy') or {})
        if kind == 'technical_restart':
            previous_intents=list(result_intents)
            outcomes=[c.read(c.regular(item/'native-outcome.json')) for item in result]
            facts=[continuation._prelaunch_original_facts(root,step,item,attempt=index)
                for index,item in enumerate(result)]
            continuation.validate_technical_restart(root,job,intent,prior_paths=result,
                prior_intents=previous_intents,outcomes=outcomes,original_facts=facts,
                policy=settings.get('resume_policy') or {})
        if kind == 'automatic_recovery':
            from . import accepted_budget
            accepted=accepted_budget.native_attempt(root,step,path)
            if accepted is None:raise ValueError('Automatic recovery has no accepted budget original')
            continuation.validate_automatic(root, step, intent, prior_record=result[-1],
                prior_intents=list(result_intents), accepted_intent=accepted['intent'],
                settings=settings, job=job, final_boundary=_boundary_for(result_intents[-1]),
                author_verified=selected_verified,check_current_session=False)
        if kind == 'reentry':
            prior=result[-1]
            saved=continuation.interruption(root,job,prior)
            source=result_intents[-1]
            selected=None
            if intent.get('context_mode','same_session')!='new_context':
                selected=saved.get('source_session')
                if not isinstance(selected,dict):
                    # Legacy markers have no retained session fact. This owner
                    # acquires control metadata only; history never reopens SDK
                    # session bodies or repeats launch-time mutable acceptance.
                    selected=continuation._interrupted_session_facts(root,step,prior)['session']
            from . import accepted_budget
            accepted=accepted_budget.native_attempt(root,step,path)
            if accepted is None:raise ValueError('Reentry has no accepted budget original')
            continuation.validate_reentry_from_facts(root,job,intent,prior,saved=saved,original=source,
                settings=settings,source_session=selected,accepted_anchor=accepted['intent'].get('budget_slice'),
                saved_checkpoint=(None if author_closeout.author_intent(source)
                    else continuation.stopped_checkpoint(prior)
                    if intent.get('context_mode')=='new_context' else None),
                accepted_intent=accepted['intent'],
                final_boundary=(_boundary_for(source) if intent.get('automatic_recovery') is not None else None),
                author_verified=selected_verified,
                prior_paths=list(result),
                prior_intents=list(result_intents))
        if kind=='author_closeout':
            author_turns += 1
            if author_turns > max_author_turns or verified_authors is None:
                raise ValueError('Author closeout accepts only the exact first or explicit second author turn')
        if author_closeout.author_intent(intent):
            if selected_verified is not None:
                author_closeout.require_intent_eligibility(root,job,intent,verified=selected_verified)
            else:
                author_closeout.require_intent_eligibility(root,job,intent)
        if kind == 'repair':
            repairs += 1
            if repairs > repair_limit:
                raise ValueError('Native repair attempts exceed their original finite authorization')
        if kind == 'fragment':
            prior = result[-1] / 'checkpoint.json'
            expected = dict(path=prior.relative_to(root).as_posix())
            if intent.get('fragment_checkpoint') != expected:
                raise ValueError('Fragment continuation changed its exact checkpoint')
        result.append(path)
        result_intents.append(intent)
    return result


def _reference(chain):
    """Build a reference from this call's fully verified chain, not a cache."""
    if len(chain) == 1 and not (chain[0] / 'stage-end.json').exists():return None
    return dict(attempt=len(chain) - 1, chain=[proof(path) for path in chain])


def reference(root, step):
    return _reference(records(root, step))


def record(root, step, attempt=None):
    chain = records(root, step)
    if attempt is not None:return record_from_chain(chain, attempt)
    seal = origin(root, step) / 'result-identity.json'
    if seal.exists() and c.read(c.regular(seal)).get('execution_ref') != _reference(chain):
        raise ValueError('Sealed native execution reference changed')
    current = chain[-1]
    return current


def record_from_chain(chain, attempt=None):
    """Project an already accepted chain without reopening its originals."""
    if attempt is None:return chain[-1]
    if type(attempt) is not int or not 0 <= attempt < len(chain):
        raise ValueError('Unknown exact native attempt')
    return chain[attempt]


def identity_from_chain(root, step, chain, attempt):
    path = record_from_chain(chain, attempt)
    return dict(path=str(path/'native-intent.json')) if attempt else dict(path=str(Path(root)/'jobs'/f'{step:03d}.json'))


def raw(root, step):
    from . import originals
    if originals.inherited(root, step):
        return originals.source_raw(originals.node(root, step))
    return record(root, step) / 'science-output.json'


def identity(root, step, attempt=None):
    path = record(root, step, attempt)
    return c.record_ref(path / 'native-intent.json') if path != origin(root, step) else c.record_ref(root / 'jobs' / f'{step:03d}.json')


def fresh_context_home(root, step, attempt, *, policy):
    """Select fresh session storage without replacing frozen auth/config."""
    if policy.get('output_only') and policy.get('native_home'):
        return dict(native_home=policy['native_home'], native_home_mode='retained')
    return dict(native_home=str(Path(root)/'native-homes'/f'{step:03d}'/f'context-{attempt:03d}'))


def fresh_context_home_matches(root, step, intent, *, policy, legacy_retained_home=None):
    """Validate new fields while retaining the historical isolated-home shape."""
    if intent.get('native_home_mode') == 'retained':
        return bool(policy.get('output_only') and policy.get('native_home')
            and (intent.get('native_home') == policy['native_home']
                or legacy_retained_home is not None and intent.get('native_home') == legacy_retained_home))
    return (intent.get('native_home_mode') is None and intent.get('native_home') ==
        str(Path(root)/'native-homes'/f'{step:03d}'/f'context-{intent["attempt"]:03d}'))


def home_from_intent(root, step, *, intent, policy, settings=None):
    """Map logical stage/context names once. Retained sessions name physical originals."""
    from . import backends
    settings = settings or {}
    logical = Path(root) / 'native-homes' / f'{step:03d}'
    inherited = policy.get('native_home') if policy.get('output_only') else None
    selected = Path(intent.get('native_home', intent.get('session', {}).get('home', inherited or logical)))
    backend = settings.get('native_backend', 'codex')
    # Author and recovery intents retain logical context names. Pi isolates
    # each context in its own directory. Standard Codex creates a new thread.
    context = selected.name.startswith('context-') and selected.name[8:].isdigit()
    if backend == 'codex' and 'codex_store' in settings and backends.selected(settings).standard:
        store = Path(settings['codex_store']['home'])
        if selected in (logical, store) or context and selected.parent == logical:
            return store
    elif backend == 'pi' and 'pi_session_root' in settings:
        base = Path(settings['pi_session_root']) / f'{step:03d}'
        if selected in (logical, base):
            return base
        if context and selected.parent in (logical, base):
            return base / selected.name
    elif (selected == logical or inherited and selected == Path(inherited)
            or context and selected.parent == logical):
        return selected
    raise ValueError('Native home differs from its exact stage namespace')


def home_for_launch(root, step, *, intent, settings):
    """Check the selected role's session path at the mutable launch boundary."""
    selected = home_from_intent(root, step, intent=intent,
        policy=settings.get('resume_policy') or {}, settings=settings)
    if selected.resolve() != selected:
        raise ValueError('Native home differs from its exact stage namespace')
    return selected


def home(root, step, attempt=0):
    """Read the accepted native home; rotation never changes the scientific job."""
    root = Path(root)
    current = record(root, step, attempt)
    intent = c.read(c.regular(current / 'native-intent.json'))
    step_settings = configuration_updates.for_step(root, step)
    if step_settings.get('role_backends'):
        from . import backends
        step_job = c.read(c.regular(root / 'jobs' / f'{step:03d}.json'))
        step_settings = backends.role_settings(step_settings, job=step_job)
    return home_for_launch(root, step, intent=intent, settings=step_settings)


def schema_transport(root, step, attempt=0):
    """One accepted negotiation stays with this exact scientific task lineage."""
    chain=records(root,step)
    if type(attempt) is not int or not 0 <= attempt < len(chain):
        raise ValueError('Unknown exact native schema transport attempt')
    return 'prompt' if any((c.read(c.regular(path/'native-intent.json')).get('automatic_recovery') or {}).get('format_fallback') is True
        for path in chain[:attempt+1]) else None


def _terminal(root, step, chain, outcome):
    """Explicit independent audit of the complete retained chain."""
    accept_current_terminal(root,step,chain,outcome)
    from . import continuation
    continuation.validate_repair_chain(root,step,chain)
    continuation.validate_fragment_chain(root,step,chain)
    for number,path in enumerate(chain[1:],1):
        intent=c.read(path/'native-intent.json')
        if intent.get('execution_wake') is not None:
            continuation.validate_wake(root,step,intent,chain[number-1],chain=chain[:number])


def accept_current_terminal(root, step, chain, outcome):
    """A terminal continuation cannot rebind its accepted intent before seal."""
    root=Path(root)
    job=c.read(c.regular(root/'jobs'/f'{step:03d}.json'))
    intents=[c.read(c.regular(path/'native-intent.json')) for path in chain]
    policy=configuration_updates.for_step(root,step)
    from . import author_closeout, budget
    receipts=[budget._attempt_receipt(root,job,path,intent=intent,
        interruption_ref=intents[index+1].get('interruption') if index+1<len(intents)
            and intents[index+1].get('continuation_kind')=='reentry' else None)
        for index,(path,intent) in enumerate(zip(chain,intents))]
    from . import continuation
    technical_facts=([continuation._prelaunch_original_facts(root,step,path,attempt=index)
        for index,path in enumerate(chain[:-1])]
        if any(intent.get('continuation_kind')=='technical_restart' for intent in intents[1:]) else [])
    processes={name:c.read(c.regular(chain[-1]/name))
        for name in ('runner-process.json','native-process.json')}
    payload=(c.science_payload(chain[-1]/'science-output.json','W',policy['handoff_protocol'])
        if any(author_closeout.author_intent(intent) for intent in intents[1:]) else None)
    return _accept_current_terminal_from_facts(root,job,chain,intents,outcome,
        processes=processes,receipts=receipts,policy=policy,payload=payload,
        task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),technical_facts=technical_facts)


def terminal_receipts_for_inventory(root,job,inventory,*,original_outcome,meter):
    """Acquire this operation's prior receipts once, retaining its current bill."""
    from . import budget
    receipts=[budget._attempt_receipt(root,job,path,intent=intent,
        interruption_ref=inventory.intents[index+1].get('interruption')
            if inventory.intents[index+1].get('continuation_kind')=='reentry' else None)
        for index,(path,intent) in enumerate(zip(inventory.chain[:-1],inventory.intents[:-1]))]
    receipts.append((inventory.record,inventory.native_intent,original_outcome,meter,False))
    return receipts


def validate_repair_sources_from_facts(job,intents,*,receipts,sources,policy):
    """Bind accepted repairs to their exact sources, without replaying science."""
    from . import budget, native_recovery
    for number,intent in enumerate(intents[1:],1):
        request=intent.get('work_repair') or intent.get('output_repair')
        if request is None:continue
        kind=intent.get('continuation_kind','repair')
        source_attempt=request.get('source_attempt') if isinstance(request,dict) else None
        if kind=='repair':
            expected_source=source_attempt==number-1
        elif kind in {'automatic_recovery','reentry'}:
            expected_source=(type(source_attempt) is int and 0<=source_attempt<number
                and (intent.get('output_repair') is None or source_attempt<number-1))
        else:
            expected_source=False
        if intent.get('attempt')!=number or not isinstance(request,dict) or not expected_source:
            raise ValueError('Accepted repair changed its exact completed source')
        prior,_,outcome,_,interrupted=receipts[source_attempt]
        if (not isinstance(request.get('code'),str) or not request['code']
                or not isinstance(request.get('diagnostic'),str)
                or request.get('outcome_ref')!=dict(path=str(prior/'native-outcome.json'))
                or request.get('raw_ref')!=outcome.get('raw_ref') or interrupted
                or type(outcome.get('returncode')) is not int or outcome['returncode']!=0
                or outcome.get('stop_reason')
                or outcome['usage']['unknown_steps'] and not budget.native_completion_known(outcome,policy,job=job)):
            raise ValueError('Accepted repair changed its exact completed source')
        source=sources[number]
        if outcome.get('output_status')=='missing':
            if outcome.get('raw_ref') is not None or source['raw_present'] or source['pending_present']:
                raise ValueError('Accepted missing output source changed')
        elif source['raw_present'] and (source['raw_ref'] is None or source['raw_ref']!=outcome.get('raw_ref')):
            raise ValueError('Accepted repair raw original changed')
        if intent.get('work_repair') is not None:
            if (job['role']!='W' or job.get('formal_review') or job.get('final_only') or job.get('purpose')=='closeout'
                    or outcome.get('output_status')=='missing' or request.get('code')!='worker_delivery_incomplete'
                    or request.get('work_evidence_ref')!=dict(path=str(prior/'work-evidence.json'))):
                raise ValueError('Accepted work repair changed its original scope')
        elif request.get('work_evidence_ref') is not None:
            raise ValueError('Output repair cannot acquire scientific work scope')
        if source_attempt<number-1:
            for idx in range(source_attempt+1,number):
                mid_intent=intents[idx]
                _,_,mid_outcome,_,mid_interrupted=receipts[idx]
                mid_req=mid_intent.get('work_repair') or mid_intent.get('output_repair')
                if (mid_req!=request or ('work_repair' in mid_intent)!=('work_repair' in intent)
                        or ('output_repair' in mid_intent)!=('output_repair' in intent)
                        or not mid_interrupted and native_recovery.completed_outcome(mid_outcome)):
                    raise ValueError('Accepted inherited repair changed its exact intermediate chain')


def accept_current_terminal_for_inventory(root,job,inventory,*,receipts):
    """Consume this owner's chain, current receipt and selected policy."""
    from . import continuation
    technical_facts=([continuation._prelaunch_original_facts(root,job['step'],path,attempt=index)
        for index,path in enumerate(inventory.chain[:-1])]
        if any(intent.get('continuation_kind')=='technical_restart' for intent in inventory.intents[1:]) else [])
    return _accept_current_terminal_from_facts(root,job,inventory.chain,inventory.intents,
        inventory.native_outcome,processes=inventory.process_receipts,receipts=receipts,
        policy=inventory.policy,payload=inventory.payload,task_ref=inventory.task_ref,
        technical_facts=technical_facts)


def _accept_current_terminal_from_facts(root,job,chain,intents,outcome,*,processes,receipts,policy,payload,task_ref,
        technical_facts=()):
    current = chain[-1]
    binding = dict(path=str(current/'native-intent.json'))
    process_boot = None
    for name in ('runner-process.json', 'native-process.json'):
        receipt = processes.get(name,{})
        if (dict(path=str(current/name)) != outcome.get('execution_processes', {}).get(name)
                or receipt.get('task_ref') != binding
                or not isinstance(receipt.get('boot_id'), str) or not receipt['boot_id']
                or process_boot is not None and receipt['boot_id'] != process_boot
                or any(type(receipt.get(key)) is not int or receipt[key] <= 0
                       for key in ('pid', 'start_ticks', 'pgid', 'sid', 'ppid'))):
            raise ValueError('Terminal continuation differs from its accepted process identity')
        process_boot = receipt['boot_id']
    from . import budget
    budget._attempt_consumption_from_facts(root,job,receipts,policy=policy,
        limits=budget.node_limits(root,job,settings=policy),task_ref=task_ref)
    from . import author_closeout, backends, continuation
    resume_policy = backends.role_settings(policy, job=job).get('resume_policy') or {}
    for number,intent in enumerate(intents[1:],1):
        if intent.get('continuation_kind')=='technical_restart':
            continuation.validate_technical_restart(root,job,intent,
                prior_paths=chain[:number],prior_intents=intents[:number],
                outcomes=[item[2] for item in receipts[:number]],
                original_facts=technical_facts[:number],policy=resume_policy)
    if any(author_closeout.author_intent(intent) for intent in intents[1:]) and payload is not None:
        # records() already validated every author intent, permit, projection,
        # call inventory and code digest in this very invocation. Check the one
        # current final response once; no verdict survives this record() call.
        if payload.get('stage_intent')!='decision':raise ValueError('Author closeout cannot reopen exploration or consultation')
