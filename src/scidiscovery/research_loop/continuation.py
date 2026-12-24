"""Explicit finite continuation of a known local failure, never a fresh replay."""
import copy
import json
import os
import time
from pathlib import Path

from . import configuration_updates
from . import budget, budget_limits, contracts as c, execution, native, native_usage, runtime, checkpoint
from .output_repair import OutputRepairRequired, WorkRepairRequired


class ResumeUnavailable(ValueError):
    pass


def _step_job_policy(root, step):
    from . import accepted_budget
    head = accepted_budget.read(root)
    job = c.read_accepted_job(root, step, head=head)
    return job, configuration_updates.policy_for_job(root, job, base=head.base, head=head), head


def _step_settings(root, step, *, policy=None, job=None):
    """Resolve one step's frozen backend settings overlay when per-role backends are declared."""
    from . import backends
    if policy is None:
        policy = configuration_updates.for_step(root, step)
    if not policy.get('role_backends'):
        return policy
    if job is None:
        job = c.read(c.regular(Path(root) / 'jobs' / f'{step:03d}.json'))
    return backends.role_settings(policy, job=job)


# Bounded carryover for pre-delivery A `resume_research` thread reuse.
# Ordinary `continue_w` / consultation keep the verified session. A newly frozen
# self-contained delivery correction can explicitly select fresh context below;
# reopening an open-ended research stage rotates when the reviewed W's
# reliably reported current window reaches either the absolute token ceiling or
# half of its model context capacity.
RESUME_RESEARCH_MAX_CONTEXT_RATIO_PERCENT = 50
RESUME_RESEARCH_MAX_CONTEXT_TOKENS = 100_000


def direct_parent_step(job):
    """Resolve a W job's logical immediate parent step from its frozen return route."""
    previous = job['step'] - 1
    if job.get('role') != 'W':
        return previous
    direct_steps = [int(Path(ref['path']).parts[2]) for ref in job.get('direct_refs', [])]
    latest = max(direct_steps, default=previous)
    if job.get('normal_resume') is not None:
        return latest
    binding = job.get('worker_continuation')
    if (isinstance(binding, dict) and type(binding.get('advice_step')) is int
            and previous not in direct_steps and binding['advice_step'] == latest
            and 0 < latest < job['step']):
        return latest
    return previous


def is_gap_resumed(job):
    return (job.get('normal_resume') is not None
        or (job.get('role') == 'W' and direct_parent_step(job) != job['step'] - 1))


def advice_parent_step(job):
    return direct_parent_step(job)


def is_first_delivery_correction(job, *, same_context, continuation_active):
    from . import delivery_review
    return (job.get('role') == 'W'
        and delivery_review.scope(job) == 'delivery_correction'
        and (not same_context or bool(continuation_active)))


def delivery_context_from_facts(job, *, parents):
    """Select a cold bounded correction from accepted facts, never prose or IO.

    A declared artifact here identifies only the retained subject of the check.
    It grants no candidate acceptance, scientific qualification or permission.
    """
    from . import delivery_review
    if delivery_review.scope(job) != 'delivery_correction':
        return None
    current=delivery_review.binding(job)
    advice=parents.get(current['step'])
    if advice is None or current['step'] != advice_parent_step(job):
        return None
    bound=delivery_review.binding(advice['job'])
    if (bound is None or bound['kind']!='delivery_review' or bound['corrections_used']!=0
            or advice['payload'].get('next_action')!='continue_w'):
        return None
    continuity=job.get('worker_continuation')
    if (not isinstance(continuity,dict) or continuity.get('version')!=1
            or continuity.get('advice_step')!=current['step']):
        return None
    requester=continuity.get('requester_step')
    source=parents.get(requester)
    request=advice['payload'].get('decision_request')
    if (source is None or source['job'].get('role')!='W' or not isinstance(request,dict)
            or set(request)!={'decision','question','change_criterion'} or request.get('decision')!='candidate'
            or any(not isinstance(request.get(key),str) or not request[key].strip()
                for key in ('question','change_criterion'))
            or any(not isinstance(facts['payload'].get('scientific_result'),str)
                or not facts['payload']['scientific_result'].strip() for facts in (source,advice))
            or any(not any(ref.get('path')==f'inputs/parents/{step:03d}/conclusion.json'
                for ref in job.get('direct_refs',[])) for step in (requester,current['step']))):
        return None
    memory=source['payload'].get('research_memory')
    candidates=memory.get('candidates') if isinstance(memory,dict) else None
    if not isinstance(candidates,list) or len(candidates)!=1 or not isinstance(candidates[0],dict):
        return None
    declared=candidates[0].get('candidate')
    if not isinstance(declared,str):
        return None
    local=Path(declared)
    if (local.is_absolute() or '..' in local.parts or '\\' in declared
            or local.as_posix()!=declared or len(local.parts)<2 or local.parts[0]!='artifacts'):
        return None
    # Candidate references and local artifact names are different identity
    # domains. Do not privilege memory over another structured nomination, or
    # equate a candidate-reference suffix with the same retained artifact.
    nominations=source['payload'].get('candidate_nominations')
    if nominations is not None and (not isinstance(nominations,dict)
            or any(not isinstance(nominations.get(field,[]),list) or nominations.get(field)
                for field in ('representatives','extras'))):
        return None
    recommendation=source['payload'].get('candidate_recommendation')
    if recommendation is not None and recommendation!=declared:
        return None
    path=f'inputs/parents/{requester:03d}/{declared}'
    retained=[row for row in source['seal'].get('materials',[]) if row.get('path')==path]
    available=[row for row in job.get('direct_materials',[]) if row.get('path')==path]
    if (len(retained)!=1 or len(available)!=1
            or type(retained[0].get('size_bytes')) is not int or retained[0]['size_bytes']<=0
            or available[0].get('size_bytes')!=retained[0]['size_bytes']):
        return None
    return dict(version=1,subject=dict(path=path,size_bytes=retained[0]['size_bytes']))


def _consultation_context_exceeds_resume_bound(job, advice_job, outcome):
    """Current-window carryover bound on pre-delivery resume_research."""
    from . import delivery_review
    if (delivery_review.scope(advice_job) != 'delivery_review'
            or delivery_review.scope(job) is not None):
        return False
    metering = outcome.get('metering')
    if not isinstance(metering, dict):
        return False
    context = metering.get('context')
    if (not isinstance(context, dict) or context.get('status') != 'last_reported'
            or context.get('current_window') is not True):
        return False
    used = context.get('total_tokens')
    capacity = context.get('model_context_window')
    if (type(used) is not int or used < 0
            or type(capacity) is not int or capacity <= 0):
        return False
    return (used >= RESUME_RESEARCH_MAX_CONTEXT_TOKENS
        or used * 100 >= capacity * RESUME_RESEARCH_MAX_CONTEXT_RATIO_PERCENT)


def consultation_binding(root, job, *, parents):
    """Bind advice to its exact W from the producer's loaded parent facts."""
    advice_step=advice_parent_step(job)
    if (job.get('role')!='W'
            or any(job.get(key) for key in ('purpose','formal_review','final_only','final_report',
                'engineering_repair','author_correction','correction_request'))
            or advice_step not in parents):
        return None
    advice=parents[advice_step]
    consultant=advice['job']
    if (consultant.get('role') not in {'H','A','E'} or consultant.get('formal_review')
            or any(consultant.get(key) for key in ('final_only','final_report',
                'engineering_repair','author_correction','correction_request'))
            or consultant.get('purpose') not in {None,'worker_consultation'}):
        return None
    from . import delivery_review
    reviewed=delivery_review.binding(consultant)
    if reviewed is not None:
        requester=_delivery_review_requester(job,advice,parents=parents,bound=reviewed)
    else:
        if (job.get('evidence_return')
                or (consultant.get('evidence_return') or {}).get('kind') is not None):
            return None
        if consultant.get('role')=='E' and (consultant.get('purpose')!='worker_consultation'
                or (consultant.get('evidence_return') or {}).get('role')!='W'):
            return None
        requester=(consultant.get('evidence_return') or {}).get('step')
        if consultant.get('purpose')!='worker_consultation':
            if consultant['role']!='A' or advice['payload'].get('next_action')!='continue_w':
                return None
            workers=[step for step,facts in parents.items() if facts['job']['role']=='W'
                and any(ref['path']==f'inputs/parents/{step:03d}/conclusion.json'
                    for ref in consultant.get('direct_refs',[]))]
            requester=max(workers,default=None)
    if requester not in parents or parents[requester]['job']['role']!='W':
        return None
    if reviewed is not None and any(not any(ref['path']==f'inputs/parents/{step:03d}/conclusion.json'
            for ref in job.get('direct_refs',[])) for step in (requester,consultant['step'])):
        return None
    source=parents[requester]
    return dict(version=1,requester_step=requester,advice_step=consultant['step'],
        requester_job=source['seal']['job_ref'],advice_job=advice['seal']['job_ref'],
        requester_seal=dict(path=str(Path(source['seal']['job_ref']['path']).parents[1]/
            'native-evidence'/f'{requester:03d}'/'result-identity.json')),
        advice_seal=dict(path=str(Path(advice['seal']['job_ref']['path']).parents[1]/
            'native-evidence'/f'{consultant["step"]:03d}'/'result-identity.json')),
        requester_native=dict(path=str(Path(source['seal']['raw_ref']['path']).parent/'native-intent.json')))


def _delivery_review_requester(job, advice, *, parents, bound):
    """Resolve pre-delivery returns without guessing an implicit A's W author."""
    from . import delivery_review
    consultant=advice['job']
    action=advice['payload'].get('next_action')
    if bound['kind']!='delivery_review' or action not in {'resume_research','continue_w'}:
        return None
    if action=='continue_w':
        if (bound['corrections_used']!=0 or delivery_review.binding(job)!=delivery_review.make(
                'delivery_correction',consultant['step'],1)):
            return None
    elif job.get('evidence_return') is not None:
        return None
    if bound['step'] not in parents:
        return None
    delivery_review.validate_parent(consultant,parents)
    reviewed=parents[bound['step']]
    if reviewed['job']['role']=='W':
        return bound['step']
    direct=[int(Path(ref['path']).parts[2]) for ref in reviewed['job'].get('direct_refs',[])]
    if any(step not in parents for step in direct):
        return None
    workers=[step for step in direct if parents[step]['job']['role']=='W']
    return workers[0] if len(workers)==1 else None


def consultation_launch(root, job, *, settings, backend, profile):
    """Produce one backend-qualified initial resume, or an honest fresh context.

    Source originals stay at their original workspace. The selected backend's
    resume transport must independently verify the successor invocation cwd,
    model and permissions before it submits the new turn.
    """
    binding=job.get('worker_continuation')
    if binding is None:return {}
    source,advice=binding.get('requester_step'),binding.get('advice_step')
    if (job.get('role')!='W'
            or type(source) is not int or type(advice) is not int or not 0<source<advice<job['step']
            or advice!=advice_parent_step(job) or binding.get('version')!=1
            or any(not any(ref['path']==f'inputs/parents/{step:03d}/conclusion.json'
                for ref in job.get('direct_refs',[])) for step in (source,advice))):
        raise ValueError('Worker consultation continuation changed its exact originals')
    delivery_context=job.get('delivery_context')
    if delivery_context is not None:
        from . import delivery_review
        subject=delivery_context.get('subject') if isinstance(delivery_context,dict) else None
        if (delivery_review.scope(job)!='delivery_correction'
                or not isinstance(delivery_context,dict) or set(delivery_context)!={'version','subject'}
                or type(delivery_context.get('version')) is not int or delivery_context['version']!=1
                or not isinstance(subject,dict) or set(subject)!={'path','size_bytes'}
                or not any(subject=={key:row.get(key) for key in ('path','size_bytes')}
                    for row in job.get('direct_materials',[]))):
            raise ValueError('Delivery correction context lost its frozen public subject')
    public=dict(version=1,requester_step=source,advice_step=advice)
    def fresh(reason):
        return dict(context_mode='new_context',worker_continuation=dict(public,
            mode='new_context',fallback_reason=reason))
    if (binding.get('requester_job')!=dict(path=str(root/'jobs'/f'{source:03d}.json'))
            or binding.get('advice_job')!=dict(path=str(root/'jobs'/f'{advice:03d}.json'))):
        return fresh('consultation_resume_inherited_source')
    if (binding.get('requester_seal')!=dict(path=str(execution.origin(root,source)/'result-identity.json'))
            or binding.get('advice_seal')!=dict(path=str(execution.origin(root,advice)/'result-identity.json'))):
        raise ValueError('Worker consultation source seal locator changed')
    if backend.recovery_capability('consultation_resume').get('status')!='supported':
        return fresh('consultation_resume_unsupported_backend')
    seal=c.read(c.regular(Path(binding['requester_seal']['path'])))
    advisor=c.read(c.regular(Path(binding['advice_seal']['path'])))
    if seal.get('job_ref')!=binding['requester_job'] or advisor.get('job_ref')!=binding['advice_job']:
        raise ValueError('Worker consultation source seal changed')
    record=Path(seal['raw_ref']['path']).parent
    original_record=execution.origin(root,source)
    relative=record.relative_to(original_record)
    if (record.resolve()!=record or relative.parts and (len(relative.parts)!=2
            or relative.parts[0]!='continuations' or not relative.parts[1].isdecimal()
            or relative.parts[1]!=f'{int(relative.parts[1]):03d}')):
        raise ValueError('Worker consultation source native namespace changed')
    if binding.get('requester_native')!=c.record_ref(record/'native-intent.json'):
        raise ValueError('Worker consultation source attempt changed')
    original=c.read(c.regular(record/'native-intent.json'))
    outcome=c.native_outcome(record)
    if (original.get('task_ref')!=binding['requester_job'] or outcome.get('raw_ref')!={
            key:seal['raw_ref'][key] for key in ('path','size_bytes')}
            or outcome.get('returncode')!=0
            or outcome.get('stop_reason') or outcome.get('terminal_observed') is not True
            or outcome.get('cleanup')!='observed_group_cleaned'):
        raise ResumeUnavailable('consultation_resume_original_unverified')
    if outcome.get('native_backend')!=backend.name:
        # Configuration revisions may legally change the selected provider.
        # native_outcome interpreted its original provider above; that known
        # terminal is retained, but another provider cannot resume its session.
        return fresh('consultation_resume_backend_changed')
    if (seal.get('control_outcome') or {}).get('stage_end_reason') in {
            'worker_context_review_due','worker_context_observation_unknown'}:
        return fresh('consultation_resume_context_rotation_required')
    advice_job=c.read(c.regular(Path(binding['advice_job']['path'])))
    if _consultation_context_exceeds_resume_bound(job,advice_job,outcome):
        return fresh('consultation_resume_context_size_exceeded')
    if delivery_context is not None:
        return fresh('delivery_correction_self_contained')
    if (original.get('native_profile')!=profile
            or ('native_subagents' in original)!=('native_subagents' in job)
            or original.get('native_subagents')!=job.get('native_subagents')):
        return fresh('consultation_resume_profile_changed')
    native_identity=outcome.get('native_identity') or {}
    retained=native_identity.get('session')
    if not isinstance(retained,dict):return fresh('consultation_resume_session_unavailable')
    home=(settings.get('resume_policy') or {}).get('native_home')
    if (not (settings.get('resume_policy') or {}).get('output_only')
            or home is None or home!=retained.get('home') or home!=native_identity.get('home')):
        return fresh('consultation_resume_shared_home_unavailable')
    if retained.get('thread_id')!=outcome.get('thread_id'):
        raise ValueError('Worker consultation source thread changed')
    from .native_usage import MetadataUnavailable
    try:
        backend.validate_resume_session(retained,c.workspace(root,source),Path(home))
        backend.validate_session_event(outcome.get('native_thread_event'),outcome['thread_id'],session=retained)
    except MetadataUnavailable:
        return fresh('consultation_resume_session_unavailable')
    return dict(context_mode='same_context',native_home=home,session=retained,
        worker_context_state=(outcome.get('metering') or {}).get('context_windows'),
        worker_continuation=dict(public,mode='resume_requested',fallback_reason=None))


def consultation_outcome(planned, *, resumed, verified):
    """Public invocation fact; a requested resume is not an observed success."""
    if planned is None:return None
    value=dict(planned)
    if value['mode']!='new_context':
        value['mode']='same_session' if resumed and verified else 'resume_unconfirmed'
    return value


def consultation_intent(job, intent, *, settings, backend):
    """Consume the accepted producer's plan; never reopen source originals."""
    binding=job.get('worker_continuation')
    public=intent.get('worker_continuation')
    if (not isinstance(binding,dict) or not isinstance(public,dict)
            or job.get('role')!='W'
            or public.get('version')!=1
            or any(public.get(key)!=binding.get(key) for key in ('requester_step','advice_step'))):
        raise ValueError('Accepted worker consultation plan changed')
    if public.get('mode')=='new_context':
        if (intent.get('context_mode')!='new_context' or intent.get('session') is not None
                or not isinstance(public.get('fallback_reason'),str) or not public['fallback_reason']):
            raise ValueError('Accepted worker consultation fallback changed')
        return dict(worker_continuation=public)
    session=intent.get('session')
    home=(settings.get('resume_policy') or {}).get('native_home')
    if (public.get('mode')!='resume_requested' or public.get('fallback_reason') is not None
            or intent.get('context_mode')!='same_context' or not isinstance(session,dict)
            or not (settings.get('resume_policy') or {}).get('output_only')
            or home is None or intent.get('native_home')!=home or session.get('home')!=home
            or backend.recovery_capability('consultation_resume').get('status')!='supported'):
        raise ValueError('Accepted worker consultation session changed')
    return dict(worker_continuation=public,session=session,
        worker_context_state=intent.get('worker_context_state'))


class AutomaticRecoveryRequired(RuntimeError):
    """Return one finite recovery decision to the owning controller writer."""
    def __init__(self, decision, *, inventory=None):
        super().__init__(decision['reason'])
        self.decision = decision
        self.inventory = inventory


def technical_stop_from_facts(job, outcome, *, recovery_available=False,
        blocked_reason=None, attempt=0, intent=None, native_intent_ref=None,
        recovery_reason=None, session_available=False):
    """Public control diagnosis from the owner's already-read originals."""
    from . import native_recovery
    quota_refused=native_recovery.quota_launch_refused(outcome,intent=intent)
    same_scope_reentry=(_prelaunch_reentry_scope(job,intent)
        and (native_recovery.attempt_not_submitted(outcome,intent=intent) or quota_refused))
    prelaunch=same_scope_reentry or native_recovery.never_started(outcome) or quota_refused
    if not prelaunch and not _native_failure_scope(job,intent,outcome):return None
    value = dict(phase='native_prelaunch' if prelaunch else 'native_failure', stage='technical_pause',
        pending_step=job['step'], pending_role=job['role'],
        reason=(outcome['stop_reason'] if prelaunch else recovery_reason or 'native_failure'), repair_scope='worker_attempt',
        recovery_available=bool(recovery_available), recheck_required=True,
        expected_attempt=attempt,
        supported_actions=['worker-resume'] if recovery_available else [])
    if not prelaunch or same_scope_reentry:
        value.update(native_intent_ref=native_intent_ref,after_interrupt=True,
            new_context=not session_available,session_available=bool(session_available))
        if native_recovery.provider_quota_exhausted(outcome.get('native_failure')):
            value.update(reason='provider_quota_exhausted',native_failure=outcome['native_failure'],
                prerequisite='Restore the provider balance or subscription, then explicitly resume this exact attempt; consumed budgets and incomplete usage remain retained.')
    if quota_refused:
        value.update(task_ref=intent.get('task_ref'),native_intent_ref=native_intent_ref,
            after_interrupt=True,new_context=not session_available,
            session_available=bool(session_available),
            provider_quota_source=outcome['provider_quota_source'],
            prerequisite='Restore the provider balance or subscription, then explicitly resume this exact unsubmitted attempt; consumed budgets and incomplete usage remain retained.')
    if blocked_reason is not None:value['blocked_reason'] = blocked_reason
    return value


def _native_failure_scope(job, intent, outcome):
    """A failed accepted task retains its role and narrow recovery scope."""
    from . import native_recovery
    return (isinstance(intent,dict) and isinstance(outcome,dict)
        and job.get('role') in {'H','W','A','E'}
        and outcome.get('native_started') is True
        and (outcome.get('terminal_observed') is False or native_recovery.completed_report_missing(outcome))
        and outcome.get('cleanup')=='observed_group_cleaned'
        and outcome.get('stop_reason') in {None,'native_failure_event'}
        and isinstance(intent.get('budget_slice'),dict))


def _special_reentry_scope(job, intent):
    """Accepted narrow tasks share the existing reentry route."""
    from . import author_closeout, delivery_review
    return bool(author_closeout.author_intent(intent)
        or any(intent.get(key) is not None for key in ('output_repair','work_repair','execution_wake'))
        or job.get('formal_review') or job.get('final_only') or job.get('final_report')
        or job.get('purpose') == 'closeout' or delivery_review.scope(job))


def _prelaunch_reentry_scope(job, intent):
    """An accepted continuation keeps its scope instead of replaying its prefix."""
    return (isinstance(intent,dict) and (_special_reentry_scope(job,intent)
        or job.get('worker_continuation') is not None and intent.get('context_mode')=='same_context'
            and isinstance(intent.get('session'),dict)
            and (intent.get('worker_continuation') or {}).get('mode')=='resume_requested'
        or type(intent.get('attempt')) is int and intent['attempt']>0
            and intent.get('continuation_kind')!='technical_restart'))


def _prelaunch_original_facts(root, step, record, *, attempt):
    """Produce exact filesystem/process observations for one failed attempt."""
    binding = (c.record_ref(root/'jobs'/f'{step:03d}.json') if attempt == 0 else
        c.record_ref(record/'native-intent.json'))
    receipt=c.read(c.regular(record/'runner-process.json'))
    return dict(_prelaunch_record_facts(record),binding=binding,receipt=receipt,
        running=runtime.process_matches(receipt,binding))


def _prelaunch_record_facts(record):
    from .native_usage import stream_binding
    return dict(stream=stream_binding(record/'native.jsonl'),
        native_process_present=(record/'native-process.json').exists() or (record/'native-process.json').is_symlink(),
        unexpected_activity=any((record/name).exists() or (record/name).is_symlink()
            for name in ('usage.json','usage-observation.json','science-output.json','result.pending.json')))


def _require_empty_prelaunch(outcome, facts):
    if facts['unexpected_activity']:
        raise ResumeUnavailable('technical_restart_unexpected_activity')
    if facts['native_process_present']:
        raise ResumeUnavailable('technical_restart_native_process_present')
    if facts['stream'] != outcome['native_stream']:
        raise ValueError('Original native stream changed')


def _require_never_started(outcome, facts):
    """Pure qualification of a stopped runner in a restartable node prefix."""
    from . import native_recovery
    if not native_recovery.never_started(outcome):
        raise ResumeUnavailable('technical_restart_original_ineligible')
    _require_empty_prelaunch(outcome,facts)
    receipt,binding=facts['receipt'],facts['binding']
    if (receipt.get('task_ref') != binding
            or not isinstance(receipt.get('boot_id'), str) or not receipt['boot_id']
            or any(type(receipt.get(key)) is not int or receipt[key] <= 0
                for key in ('pid','start_ticks','pgid','sid','ppid'))):
        raise ValueError('Original prelaunch runner identity changed')
    if facts['running']:
        raise ResumeUnavailable('worker_resume_original_running')


def validate_technical_restart(root, job, intent, *, prior_paths, prior_intents, outcomes, original_facts, policy):
    """A new attempt can replace only the same never-submitted task prefix."""
    number = intent.get('attempt')
    if (type(number) is not int or number < 1 or number != len(prior_paths)
            or intent.get('continuation_kind') != 'technical_restart'
            or len(prior_intents) != number or len(outcomes) != number or len(original_facts) != number
            or intent.get('technical_restart') != dict(source_attempt=number-1,
                outcome_ref=c.record_ref(prior_paths[-1]/'native-outcome.json'))
            or intent.get('session') is not None or intent.get('context_mode') != 'new_context'
            or not execution.fresh_context_home_matches(root, job['step'], intent, policy=policy)
            or any(intent.get(key) is not None for key in
                ('automatic_recovery','output_repair','work_repair','execution_wake','interruption'))):
        raise ValueError('Technical restart changed its exact original scope')
    for index,(path,source,outcome) in enumerate(zip(prior_paths,prior_intents,outcomes)):
        if index and source.get('continuation_kind') != 'technical_restart':
            raise ValueError('Technical restart cannot replace previously submitted science')
        _require_never_started(outcome,original_facts[index])


def _technical_restart_gate(root, job, paths, intents, outcomes, *, head, settings):
    """Read current admission once, without accepting scientific output."""
    from . import backends, correction, fork_runtime
    current=intents[-1]
    if current.get('continuation_kind')!='technical_restart' and _prelaunch_reentry_scope(job,current):
        raise ResumeUnavailable('technical_restart_original_ineligible')
    if (execution.origin(root,job['step'])/'result-identity.json').exists():
        raise ResumeUnavailable('technical_restart_stage_already_sealed')
    if (root/'pause.request').exists() or head['closeout'] is not None or head['final_return'] is not None:
        raise ResumeUnavailable('worker_resume_paused_or_closeout')
    if correction.gate(root,job['step']-1) is not None:
        raise ResumeUnavailable('worker_resume_correction_paused')
    if (head.current_job is None or head.current_job['step'] != job['step']
            or head.current_job['job_ref'] != c.record_ref(root/'jobs'/f'{job["step"]:03d}.json')):
        raise ResumeUnavailable('technical_restart_current_job_changed')
    if any((execution.origin(root,later)/'native-intent.json').exists()
            for later in fork_runtime.local_steps(root,include_native=True) if later > job['step']):
        raise ResumeUnavailable('worker_resume_successor_present')
    capability=backends.selected(backends.role_settings(settings, job=job)).recovery_capability('technical_restart')
    if capability.get('status') != 'supported':
        raise ResumeUnavailable('technical_restart_unsupported_backend')
    original_facts=[]
    for index,(path,intent,outcome) in enumerate(zip(paths,intents,outcomes)):
        if index and intent.get('continuation_kind') != 'technical_restart':
            raise ResumeUnavailable('technical_restart_original_ineligible')
        facts=_prelaunch_original_facts(root,job['step'],path,attempt=index)
        _require_never_started(outcome,facts)
        original_facts.append(facts)
    node_limits=budget.node_limits(root,job,settings=settings)
    if node_limits is None:
        raise ResumeUnavailable('technical_restart_budget_unavailable')
    budget._attempt_consumption_from_facts(root,job,
        [(path,intent,outcome,None,False) for path,intent,outcome in zip(paths,intents,outcomes)],
        policy=settings,limits=node_limits,task_ref=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json'))
    reason=budget.node_admission(root,job)
    if reason is not None:raise ResumeUnavailable(reason)
    limits=budget.snapshot(root)
    meter=native.usage(root)
    if (budget_limits.reached(limits['seconds_remaining'])
            or limits['max_tokens'] is not None and meter['accounted_tokens'] >= limits['max_tokens']
            or budget.used_steps(root) >= limits['max_steps']):
        raise ResumeUnavailable('worker_resume_budget_unavailable')
    return original_facts


def technical_stop(root, job, record, outcome):
    """Status owner qualifies an actionable pause using current admission."""
    stopped,_=technical_stop_facts(root,job,record,outcome)
    return stopped


def technical_stop_facts(root, job, record, outcome):
    """Produce public diagnosis and private originals for this control owner."""
    from . import accepted_budget, native_recovery
    quota_candidate=outcome.get('stop_reason')=='provider_quota_exhausted' and outcome.get('native_started') is False
    if (outcome.get('stop_reason') not in native_recovery.PRELAUNCH_REASONS
            and not quota_candidate
            and not (outcome.get('native_started') is True
                and (outcome.get('terminal_observed') is False or native_recovery.completed_report_missing(outcome))
                and outcome.get('cleanup')=='observed_group_cleaned'
                and outcome.get('stop_reason') in {None,'native_failure_event'})):
        return None,None
    root=Path(root)
    schedule_path=record/'automatic-recovery.json'
    schedule=c.read(c.regular(schedule_path)) if schedule_path.exists() else {}
    if schedule.get('status') in {'waiting','ready'}:return None,None
    head=accepted_budget.read(root)
    policy=c.settings_for_job(root,job,base=head.base,head=head)
    accepted=list(execution.accepted_attempts_from_facts(root,job['step'],job=job,
        base=head.base,policy=policy,head=head,task_ref=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json')))
    paths=[path for path,_ in accepted];intents=[row['intent'] for _,row in accepted]
    attempt=len(paths)-1
    if not paths or paths[-1] != record:return None,None
    facts=dict(head=head,intent=intents[-1],schedule=schedule,attempt=attempt,
        source_verified=False,stopped_writer=None)
    quota_refused=native_recovery.quota_launch_refused(outcome,intent=intents[-1])
    prelaunch=native_recovery.attempt_not_submitted(outcome,intent=intents[-1])
    prelaunch_reentry=prelaunch and _prelaunch_reentry_scope(job,intents[-1])
    if quota_candidate and not quota_refused:return None,None
    if quota_refused or prelaunch_reentry or not native_recovery.never_started(outcome):
        original=intents[-1]
        if not quota_refused and not prelaunch_reentry and not _native_failure_scope(job,original,outcome):return None,None
        from . import backends, correction, profiles
        available=False;reason=None;session_available=False
        try:
            if (head.current_job is None or head.current_job['step']!=job['step']
                    or head.current_job['job_ref']!=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json')):
                raise ResumeUnavailable('unexpected_recovery_current_job_changed')
            boundary,same_scope=_final_boundary_same_scope(root,job['step'],job,original,
                final_barrier=head['final_return'],closeout_begin=head['closeout'])
            if boundary and not same_scope:
                raise ResumeUnavailable('unexpected_recovery_final_boundary_changed')
            if correction.gate(root,job['step']-1) is not None:
                raise ResumeUnavailable('worker_resume_correction_paused')
            if not prelaunch_reentry:_native_writer_facts(record,outcome)
            facts['source_verified']=True
            facts['stopped_writer']=_owner_interruption_proof(record,
                execution.identity(root,job['step'],attempt),outcome,budget.clock_stamp(),
                intent=original,accepted_meter=accepted[-1][1].get('meter'))
            profiles.validate_intent(policy,job,original)
            role_policy=backends.role_settings(policy,job=job)
            backend=backends.selected(role_policy).for_job(job)
            # A missing resumable session selects fresh context; it is not
            # permission to freeze this already accepted task's recovery.
            try:
                facts['session']=_automatic_session_from_facts(root,job['step'],outcome,
                    original=original,policy=role_policy)
                session_available=backend.supports_resume
                if quota_refused and not _special_reentry_scope(job,original):
                    used=sum(item.get('continuation_kind') in {'repair','operator_resume'}
                        and item.get('session') is not None for item in intents)
                    session_available=session_available and used < (role_policy.get('resume_policy') or {}).get('max_attempts',0)
            except (ResumeUnavailable,OSError,ValueError,KeyError,TypeError):
                facts['session']=None
            limits=budget.snapshot(root)
            observed=accepted_budget.usage(root,head=head)
            if (budget_limits.reached(limits['seconds_remaining'])
                    or budget_limits.reached(budget_limits.remaining(limits['max_tokens'],
                        observed['accounted_tokens']))):
                raise ResumeUnavailable('worker_resume_budget_unavailable')
            available=True
        except (ResumeUnavailable,budget.NodeBudgetUnavailable) as error:
            reason=getattr(error,'reason',str(error))
        except (OSError,ValueError,KeyError,TypeError):
            reason='unexpected_recovery_original_unverified'
        return technical_stop_from_facts(job,outcome,intent=original,
            native_intent_ref=c.record_ref(record/'native-intent.json'),
            recovery_available=available,blocked_reason=reason,attempt=attempt,
            session_available=session_available,
            recovery_reason=schedule.get('limitation') or schedule.get('reason')),facts
    outcomes=[c.read(c.regular(path/'native-outcome.json')) for path in paths[:-1]]+[outcome]
    try:
        _technical_restart_gate(root,job,paths,intents,outcomes,head=head,settings=policy)
        available=True;reason=None
    except (ResumeUnavailable,budget.NodeBudgetUnavailable) as error:
        available=False;reason=getattr(error,'reason',str(error))
    except OSError:
        available=False;reason='technical_restart_original_unverified'
    return technical_stop_from_facts(job,outcome,recovery_available=available,
        blocked_reason=reason,attempt=attempt),facts


def _start_technical_restart(root, step, paths, *, outcome, expected_attempt):
    """Explicit replacement of a proven non-submission, never thread resume."""
    from . import accepted_budget, profiles
    root=Path(root)
    expected=0 if expected_attempt is None else expected_attempt
    if type(expected) is not int or expected < 0:
        raise ValueError('Technical restart requires an exact source attempt')
    intents=[c.read(c.regular(path/'native-intent.json')) for path in paths]
    if expected < len(paths)-1:
        replacement=intents[expected+1]
        if (replacement.get('continuation_kind') != 'technical_restart'
                or (replacement.get('technical_restart') or {}).get('source_attempt') != expected):
            raise ResumeUnavailable('technical_restart_source_attempt_changed')
        # A repeated operation collects the replacement it already accepted.
        # It cannot silently turn a failed replacement into another submission.
        return native.wait_native(root,step)
    if expected != len(paths)-1:
        raise ResumeUnavailable('technical_restart_source_attempt_changed')
    job=validate_task(root,step)
    head=accepted_budget.read(root)
    settings=c.settings_for_job(root,job,base=head.base,head=head)
    outcomes=[c.read(c.regular(path/'native-outcome.json')) for path in paths[:-1]]+[outcome]
    original_facts=_technical_restart_gate(root,job,paths,intents,outcomes,head=head,settings=settings)
    original=intents[0]
    profiles.validate_intent(settings,job,original)
    binding=profiles.binding(settings,job)
    # The failed attempt remains missing its billing receipt. Closing accepted
    # accounting retains that unknown coverage and all previously charged cost.
    current=head['current_native']
    if current is not None:
        if current['record'] != paths[-1].relative_to(root).as_posix():
            raise ResumeUnavailable('technical_restart_current_attempt_changed')
        accepted_budget.accept_terminal_from_base(root,step,paths[-1],base=head.base,
            meter=None,unknown=True,metering=outcome.get('metering'))
    budget.transition(root,'advance','explicit_technical_restart')
    anchor=budget.accept_continuation(root,job,paths)
    number=len(paths)
    record=execution.origin(root,step)/'continuations'/f'{number:03d}'
    from . import backends as _backends
    role_settings = _backends.role_settings(settings, job=job)
    intent=dict(step=step,attempt=number,continuation_kind='technical_restart',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        context_mode='new_context',**execution.fresh_context_home(root,step,number,
            policy=role_settings.get('resume_policy') or {}),
        **binding,task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),
        root_intent_ref=c.record_ref(paths[0]/'native-intent.json'),previous=execution.proof(paths[-1]),
        budget_slice=anchor,technical_restart=dict(source_attempt=number-1,
            outcome_ref=c.record_ref(paths[-1]/'native-outcome.json')))
    validate_technical_restart(root,job,intent,prior_paths=paths,prior_intents=intents,
        outcomes=outcomes,original_facts=original_facts,policy=role_settings.get('resume_policy') or {})
    record.mkdir(parents=True,exist_ok=True)
    accepted_budget.accept_native(root,step,record,intent)
    # run_native repeats the backend's real capability/permission preflight in
    # its unchanged launch path before it can submit any model request.
    runtime.start(root,step,number)
    return native.wait_native(root,step,_reentry_started=True)


def automatic_source(root, step, record):
    """Interpret retained native failures while verifying original native facts.

    The saved failure projection is a diagnostic, not recovery authority. Read
    its current interpretation from the exact native stream without rewriting
    that stream or receipt; terminal, activity and session facts must still
    agree with the original process outcome.
    """
    from . import backends
    policy = _step_settings(root, step)
    backend = backends.selected(policy)
    if backend.recovery_capability('automatic_recovery').get('status') != 'supported':
        raise ResumeUnavailable('automatic_recovery_unsupported_backend')
    outcome = c.native_outcome(record)
    intent = c.read(c.regular(record / 'native-intent.json'))
    return _automatic_source_from_facts(record, policy=policy, intent=intent, outcome=outcome)


def known_recovery_stop(record, *, policy, intent, outcome):
    """Positive terminal/rejection evidence for closing an exhausted shared clock."""
    from . import native_recovery, native_usage
    outcome=_native_writer_facts(record,outcome)
    diagnostic=native_usage.transport_diagnostic(outcome.get('technical_diagnostic'))
    if (outcome.get('native_started') is not True or type(outcome.get('returncode')) is not int
            or outcome.get('cleanup')!='observed_group_cleaned' or outcome.get('terminal_observed') is not False
            or outcome.get('stop_reason') not in {None,'native_failure_event'}):
        return False
    if outcome.get('technical_diagnostic') is not None:
        return diagnostic is not None and diagnostic['original_call_state'] in {'terminal','not_submitted'}
    failure=outcome.get('native_failure') or {}
    if native_recovery.recoverable_source(outcome):
        if (failure.get('not_accepted') is True and outcome.get('native_activity_observed') is False
                or failure.get('event_type') in {'turn.failed','turn.interrupted','turn.incomplete'}
                    and 'native_process_exit' not in failure.get('codes',[])):
            return True
        # The representative may be an earlier error of equal rank. The
        # owner's compact list retains every event, including synthetic
        # process-exit incompletions that do not establish a terminal turn.
        facts=outcome.get('terminal_evidence')
        if (isinstance(facts,dict) and type(facts.get('version')) is int and facts['version']==1
                and facts.get('source')=='native_owner_v1' and facts.get('ambiguous') is False
                and facts.get('thread')==outcome.get('thread_id')
                and facts.get('activity') is outcome['native_activity_observed']):
            rows=facts.get('failures')
            if (isinstance(rows,list) and 0<len(rows)<=256 and all(isinstance(row,dict) for row in rows)
                    and any(row.get('event_type') in ('turn.failed','turn.interrupted') for row in rows)):
                return True
    return (outcome.get('native_format_rejected') is True and
        _format_source_from_facts(record,policy=policy,intent=intent,outcome=outcome) is not None)


def _native_writer_facts(record, outcome):
    """Use the exact stopped writer's compact facts and bound original stat."""
    from .native_usage import stream_binding
    expected = outcome.get('native_stream')
    if not isinstance(expected, dict):
        raise ResumeUnavailable('native_compact_control_facts_unavailable')
    if stream_binding(Path(record) / 'native.jsonl') != expected:
        raise ValueError('Original native stream changed')
    if (type(outcome.get('terminal_observed')) is not bool
            or type(outcome.get('native_activity_observed')) is not bool):
        raise ValueError('Native writer control facts are unavailable')
    return outcome


def _automatic_source_from_facts(record, *, policy, intent, outcome, job=None):
    """Accepted writer facts already own native failure/activity/session meaning."""
    from . import backends
    backend = backends.selected(backends.role_settings(policy, job=job))
    if backend.recovery_capability('automatic_recovery').get('status') != 'supported':
        raise ResumeUnavailable('automatic_recovery_unsupported_backend')
    return dict(_native_writer_facts(record, outcome))


def format_source(root, step, record):
    """Verify pre-science format rejection from originals, not saved diagnostics.

    Older receipts may retain an unknown error projection. That projection is
    never authority for negotiation; the complete raw native stream supplies
    the positive request rejection, with every other retained fact checked.
    """
    from . import backends
    policy = _step_settings(root, step)
    backend = backends.selected(policy)
    if backend.recovery_capability('format_fallback').get('status') != 'supported':return None
    outcome = c.read(c.regular(record / 'native-outcome.json'))
    if not _format_source_outcome(outcome):return None
    intent = c.read(c.regular(record / 'native-intent.json'))
    return _format_source_from_facts(record, policy=policy, intent=intent, outcome=outcome)


def _format_source_outcome(outcome):
    return not (outcome.get('terminal_observed') is not False or type(outcome.get('returncode')) is not int
            or outcome['returncode'] == 0 or outcome.get('stop_reason') not in {None,'native_failure_event'}
            or outcome.get('cleanup') != 'observed_group_cleaned'
            or outcome.get('native_schema_transport', 'native_flag') != 'native_flag')


def _format_source_from_facts(record, *, policy, intent, outcome, job=None):
    from . import backends
    backend = backends.selected(backends.role_settings(policy, job=job))
    if backend.recovery_capability('format_fallback').get('status') != 'supported' or not _format_source_outcome(outcome):
        return None
    facts = _native_writer_facts(record, outcome)
    return dict(facts, format_rejected=True) if facts.get('native_format_rejected') is True else None


def _automatic_session(root, step, original, outcome, policy):
    return _automatic_session_from_facts(root,step,outcome,original=original,policy=policy)


def _automatic_session_from_facts(root, step, outcome, *, original, policy, job=None):
    from . import backends
    from .native_usage import MetadataUnavailable
    identity = outcome.get('native_identity') or {}
    backend=backends.selected(backends.role_settings(policy, job=job))
    if backend.recovery_capability('resume').get('status')!='supported':
        raise ResumeUnavailable('worker_resume_unsupported_backend')
    retained = original.get('session') or {}
    if _pending_consultation_handoff(original,outcome) is not None:
        # This task's first turn never attached. Its accepted resume still
        # names the requester W's session, even if this slot has no thread ID.
        source_work=consultation_resume_workspace(root,step,intent=original)
        try:
            backend.validate_resume_session(retained,source_work,retained['home'])
        except (MetadataUnavailable, OSError, ValueError) as error:
            raise ResumeUnavailable('worker_resume_metadata_unavailable') from error
        return retained
    # The stopped writer owns the current session facts; a resumed invocation
    # can advance them beyond the session retained in its launch intent.
    if (identity.get('session') is None and retained
            and outcome.get('thread_id') == retained.get('thread_id')):
        try:
            backend.validate_resume_session(retained,c.workspace(root,step),retained['home'])
        except ResumeUnavailable:
            raise
        except (MetadataUnavailable, OSError, ValueError) as error:
            raise ResumeUnavailable('worker_resume_metadata_unavailable') from error
        return retained
    facts=dict(session=identity.get('session'),thread=outcome.get('thread_id'),
        home=identity.get('home'),thread_event=outcome.get('native_thread_event'))
    return _session_from_facts(root,step,facts,backend=backend,
        home=identity.get('home'),session_path=identity.get('path'),identity_proof=False)


def _accepted_automatic_session(outcome, *, original, backend, intent=None):
    """Project retained identity only; exact ledger acceptance owns qualification.

    The caller must already match the complete accepted automatic intent.
    Session files are mutable transport context, not historical chain evidence.
    """
    identity=outcome.get('native_identity') or {}
    retained=original.get('session') or {}
    handoff=_pending_consultation_handoff(original,outcome)
    if handoff is not None:
        # Same selection as admission: an undelivered first turn still names
        # the requester session accepted in this exact chain. Launch preflight
        # separately checks that session in the requester workspace, so the
        # accepted successor must keep the binding that selects it.
        if intent is not None and intent.get('worker_continuation')!=handoff:
            raise ValueError('Accepted automatic recovery lost its undelivered Worker consultation handoff')
        return retained
    if (identity.get('session') is None and retained
            and outcome.get('thread_id')==retained.get('thread_id')):
        return retained
    value=identity.get('session')
    if not isinstance(value,dict):
        raise ResumeUnavailable('worker_resume_metadata_unavailable')
    locator=identity.get('path')
    if (not isinstance(outcome.get('thread_id'),str) or not outcome['thread_id']
            or value.get('thread_id')!=outcome['thread_id']
            or identity.get('home')!=value.get('home') or not isinstance(identity.get('home'),str)
            or locator is not None and locator!=value.get('path')):
        raise ValueError('Accepted automatic recovery source session identity changed')
    backend.validate_session_event(outcome.get('native_thread_event'),outcome['thread_id'],session=value)
    return value


_AUTHOR_SCOPE_FIELDS = (
    'author_closeout',
    'author_closeout_facts',
    'worker_view_version',
    'author_closeout_science_facts',
    'author_context_version',
    'author_closeout_science_context',
)


_UNSET = object()


def _final_boundary_same_scope(root, step, job, original, *, final_barrier=_UNSET, closeout_begin=_UNSET):
    from . import accepted_budget
    has_ledger = (Path(root) / accepted_budget.HEAD).exists() or (Path(root) / 'settings.json').exists()
    if final_barrier is _UNSET:
        final = (budget.final_a_barrier(root)
            if has_ledger or getattr(budget.final_a_barrier, '__module__', None) != budget.__name__ else None)
    else:
        final = final_barrier
    if closeout_begin is _UNSET:
        closeout = (budget.closeout_state(root)['begin']
            if has_ledger or getattr(budget.closeout_state, '__module__', None) != budget.__name__ else None)
    else:
        closeout = closeout_begin
    boundary = bool(job.get('final_only') or job.get('purpose') == 'closeout'
        or final is not None or closeout is not None)
    same_scope = bool(
        final is not None and final['step'] == step
        and (original.get('budget_slice') or {}).get('final_return') is not None
        or final is None and closeout is not None and step >= closeout.get('first_step', 1)
        and (job.get('purpose') == 'closeout' or job.get('final_only') or job.get('final_report'))
    )
    return boundary, same_scope


def _completed_outcome(record):
    from . import native_recovery
    outcome_path = Path(record) / 'native-outcome.json'
    if not outcome_path.exists():
        return False
    outcome = c.native_outcome(record)
    return native_recovery.completed_outcome(outcome)


def _valid_inherited_repair(root, step, paths, original, *, prior_intents=None):
    has_out = original.get('output_repair') is not None
    has_work = original.get('work_repair') is not None
    if has_out == has_work:
        return False
    repair_key = 'work_repair' if has_work else 'output_repair'
    other_key = 'output_repair' if has_work else 'work_repair'
    request = original[repair_key]
    if not isinstance(request, dict):
        return False
    source_attempt = request.get('source_attempt')
    if type(source_attempt) is not int or not 0 <= source_attempt < len(paths) - 1:
        return False
    first_idx = source_attempt + 1
    first_record = paths[first_idx]
    try:
        first_intent = (prior_intents[first_idx] if prior_intents is not None
            else c.read(c.regular(first_record / 'native-intent.json')))
    except (OSError, ValueError):
        return False
    allowed_first = {'repair', 'automatic_recovery'} if has_work else {'repair'}
    if (first_intent.get('continuation_kind', 'repair') not in allowed_first
            or first_intent.get(repair_key) != request
            or first_intent.get(other_key) is not None):
        return False
    for idx in range(first_idx, len(paths)):
        try:
            item_intent = (prior_intents[idx] if prior_intents is not None
                else c.read(c.regular(paths[idx] / 'native-intent.json')))
        except (OSError, ValueError):
            return False
        if item_intent.get(repair_key) != request or item_intent.get(other_key) is not None:
            return False
        if idx > first_idx and item_intent.get('continuation_kind') not in {'automatic_recovery', 'reentry'}:
            return False
        if _completed_outcome(paths[idx]):
            return False
        if (idx < len(paths) - 1 and not (paths[idx] / 'native-outcome.json').exists()
                and not (paths[idx] / 'interruption.json').exists()):
            return False
    try:
        accepted = _accepted_repair_request(root, step, first_intent, paths[source_attempt], accepted_record=first_record)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return accepted == request


def _missing_repair_source_projection(source_attempt):
    """Frozen public missing evidence; never upgrade it from later draft bytes."""
    spec=dict(version=1,path='work/repair-source-output.json',
        source_attempt=source_attempt,status='source_unavailable')
    content=(json.dumps(dict(status='source_unavailable',
        diagnostic='Original repair draft is missing or unavailable for public projection.',
        scope='Continue only the accepted repair using available task evidence; retain missing evidence and reconcile original calls without replay.'))+'\n').encode('utf-8')
    return spec,content


def _acquire_repair_source_projection(root, step, paths, original, *, settings=None):
    from . import native_recovery, public_output
    repair_req = original.get('work_repair') or original.get('output_repair')
    if not isinstance(repair_req, dict):
        return None, None
    source_attempt = repair_req.get('source_attempt')
    if type(source_attempt) is not int or not 0 <= source_attempt < len(paths):
        return None, None
    source_record = paths[source_attempt]
    # Missing or private drafts are missing evidence for the accepted repair,
    # not a new permission gate. Freeze only a public diagnostic, never bytes
    # from an unprojectable original or its private host locator.
    unavailable=_missing_repair_source_projection(source_attempt)
    try:
        source_outcome = c.native_outcome(source_record)
    except (OSError, ValueError):
        return unavailable
    raw_ref = repair_req.get('raw_ref')
    raw_path = source_record / 'science-output.json'
    if (source_outcome.get('output_status') == 'missing'
            or not isinstance(raw_ref, dict) or not raw_path.exists()):
        return unavailable
    try:
        actual_ref = c.file_ref(c.regular(raw_path, limit=1024 * 1024))
    except (OSError, ValueError):
        return unavailable
    if actual_ref != raw_ref or raw_ref != source_outcome.get('raw_ref'):
        return unavailable
    raw_bytes = raw_path.read_bytes()
    if len(raw_bytes) != raw_ref.get('size_bytes'):
        return unavailable
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        return unavailable
    root_path = Path(root)
    root_str = str(root_path)
    resolved_root = str(root_path.resolve())
    forbidden = {
        resolved_root,
        'native-evidence', 'native-homes', 'control-ledger',
        'host-recovery', 'host-runtime', 'host-delivery', 'execution-authority',
    }
    if root_str not in {'', '.'}:
        forbidden.add(root_str)
    if any(marker and marker in text for marker in forbidden) or native_recovery.redact(text) != text:
        return unavailable
    # The acquisition owner supplies its loaded effective policy. Without it,
    # disclose missing evidence while retaining private original bytes.
    if settings is None:
        return unavailable
    cleaner = public_output.cleaner(root, settings)
    if cleaner(text, len(text) + 1024) != text:
        return unavailable
    return dict(
        version=1,
        path='work/repair-source-output.json',
        source_attempt=source_attempt,
        raw_ref=raw_ref,
        status='unverified_author_draft',
    ), raw_bytes


def _repair_source_projection_spec(root, step, paths, original, *, settings=None):
    return _acquire_repair_source_projection(root, step, paths, original, settings=settings)[0]


def _pending_consultation_handoff(original, outcome):
    """Carry an undelivered first turn only with positive native-owner proof.

    A retained thread does not prove that this task's initial advice reached
    it. Conversely, absent or uncertain transport evidence never permits
    repeating that handoff, including for historical accepted attempts.
    """
    from . import native_recovery
    handoff=original.get('worker_continuation')
    if (not isinstance(handoff,dict) or handoff.get('mode')!='resume_requested'
            or not isinstance(original.get('session'),dict) or not isinstance(outcome,dict)):
        return None
    if (native_recovery.attempt_not_submitted(outcome,intent=original)
            or native_recovery.quota_launch_refused(outcome,intent=original)):
        return handoff
    from .native_usage import transport_diagnostic
    retained=original['session'];identity=outcome.get('native_identity') or {}
    meter=outcome.get('metering') or {}
    if not isinstance(meter,dict):return None
    tokens=meter.get('tokens') or {};calls=meter.get('calls') or {}
    terminal=outcome.get('terminal_evidence') or {};failure=outcome.get('native_failure')
    if (any(not isinstance(value,dict) for value in (identity,tokens,calls,terminal))
            or any(not isinstance(retained.get(key),str) or not retained[key]
                for key in ('thread_id','path','home'))):
        return None
    thread=retained['thread_id']
    # Shared zero-activity facts. This slot's locators are either absent or
    # only the inherited accepted values; neither proves a new attachment.
    unused=(outcome.get('native_activity_observed') is False
        and outcome.get('terminal_observed') is False
        and outcome.get('raw_ref') is None and outcome.get('output_status') in (None,'missing')
        and identity.get('session') in (None,retained)
        and meter.get('turn_id') is None and meter.get('thread_id') in (None,thread)
        and meter.get('session_binding') in (None,retained)
        and not any(calls.values())
        and not terminal.get('activity') and not terminal.get('ambiguous')
        and terminal.get('thread') in (None,thread)
        and all(terminal.get(key) is None for key in ('terminal','final','completed_before')))
    if not unused:return None
    if outcome.get('stop_reason')=='operator_interrupt':
        return handoff if _presubmission_operator_interrupt(original,outcome) else None
    # A launched transport can positively reject initialization before the
    # resumed turn is submitted. The ordinary automatic-recovery gates still
    # decide whether any successor is admissible; this only carries its first
    # handoff when the exact inherited thread has no new turn or activity.
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    if (diagnostic is None or diagnostic['original_call_state']!='not_submitted' or diagnostic['turn_bound']
            or not isinstance(failure,dict) or failure.get('not_accepted') is not True
            or outcome.get('native_started') is not True
            or type(outcome.get('returncode')) is not int or outcome['returncode']==0
            or outcome.get('stop_reason') not in {None,'native_failure_event'}
            or outcome.get('cleanup')!='observed_group_cleaned'
            or meter.get('has_observation') is not False
            or not all(type(tokens.get(key)) is int and tokens[key]==0
                for key in ('input_tokens','cached_input_tokens','output_tokens'))):
        return None
    if diagnostic['thread_bound']:
        bound=(outcome.get('thread_id')==thread
            and identity.get('path')==retained['path'] and identity.get('home')==retained['home'])
    else:
        # Stage 1/2 app-server refusal: the native owner kept this explicit
        # rejection instead of rewriting it as a changed thread. No thread
        # event was reported; any locator is the accepted inherited one.
        bound=('native_rpc_rejected' in (failure.get('codes') or ())
            and failure.get('submission_stage') in (1,2)
            and outcome.get('native_thread_event') is None
            and outcome.get('thread_id') in (None,thread)
            and identity.get('path') in (None,retained['path'])
            and identity.get('home') in (None,retained['home']))
    return handoff if bound else None


def _presubmission_operator_interrupt(original, outcome):
    """The native owner's explicit interrupt before any process was started."""
    facts=outcome.get('operator_interrupt')
    request=facts.get('request') if isinstance(facts,dict) else None
    stream=outcome.get('native_stream')
    metering=outcome.get('metering') or {}
    tokens=metering.get('tokens') if isinstance(metering,dict) else None
    report=outcome.get('budget_slice')
    position=facts.get('position') if isinstance(facts,dict) else None
    retained=original['session'];identity=outcome.get('native_identity') or {}
    return (isinstance(request,dict) and type(facts.get('version')) is int and facts['version']==1
        and set(facts)=={'version','position','request'}
        and all(type(request.get(key)) is int for key in ('version','step','attempt'))
        and outcome.get('thread_id') in (None,retained['thread_id'])
        and identity.get('path') in (None,retained['path'])
        and identity.get('home') in (None,retained['home'])
        and request==dict(version=1,reason='operator_interrupt',step=original.get('step'),
            attempt=original.get('attempt',0),task_ref=original.get('task_ref'),
            native_intent_ref=request.get('native_intent_ref'))
        and isinstance(request.get('native_intent_ref'),dict)
        and set(request['native_intent_ref'])=={'path'}
        and isinstance(request['native_intent_ref'].get('path'),str)
        and request['native_intent_ref']['path'].endswith('/native-intent.json')
        and (position=='before_native_logs' and stream is None
            or position=='before_native_launch' and isinstance(stream,dict)
                and type(stream.get('size_bytes')) is int and stream['size_bytes']==0)
        and outcome.get('native_started') is False and outcome.get('returncode') is None
        and outcome.get('cleanup') is None and outcome.get('native_failure') is None
        and outcome.get('native_thread_event') is None and outcome.get('technical_diagnostic') is None
        and not outcome.get('execution_processes')
        and (outcome.get('shared_inputs') or {}).get('enforcement')=='not_started'
        and isinstance(tokens,dict) and not any(tokens.values())
        and metering.get('has_observation') is not True
        and (report is None or isinstance(report,dict) and report.get('usage_observed',False) is False
            and all(report.get(key,0)==0 for key in ('input_tokens','cached_input_tokens','output_tokens'))))


def _validate_consultation_handoff(original, intent, outcome, *, accepted_intent=None):
    if intent==accepted_intent:
        # Admission already qualified this exact immutable ledger original.
        # Retained reads check inheritance without repeating that acceptance.
        # Older recoveries omitted the field; absence makes no delivery claim.
        if 'worker_continuation' not in intent:return
        expected=(original.get('worker_continuation')
            if intent.get('context_mode')!='new_context' else None)
    else:
        expected=(_pending_consultation_handoff(original,outcome)
            if intent.get('context_mode')!='new_context' else None)
    if intent.get('worker_continuation')!=expected:
        raise ValueError('Recovery changed its undelivered Worker consultation handoff')


def consultation_resume_workspace(root, step, *, intent):
    """Select the requester from the original or accepted pending binding."""
    handoff=intent.get('worker_continuation')
    if handoff is None:return c.workspace(root,step)
    requester,advice=handoff.get('requester_step'),handoff.get('advice_step')
    if (handoff.get('version')!=1 or intent.get('step')!=step
            or type(requester) is not int or type(advice) is not int
            or not 0<requester<advice<step):
        raise ValueError('Pending Worker consultation changed its exact requester')
    return c.workspace(root,requester)


def _propagate_narrow_scope(original, intent, *, last_record, new_record, set_context_mode=None, inherit_repairs=True,
        source_outcome=None):
    from . import author_closeout
    narrow = False
    if inherit_repairs:
        for key in ('output_repair', 'work_repair', 'execution_wake'):
            if original.get(key) is not None:
                intent.setdefault(key, copy.deepcopy(original[key]))
                narrow = True
    if author_closeout.author_intent(original):
        for key in _AUTHOR_SCOPE_FIELDS:
            if key in original:
                intent[key] = copy.deepcopy(original[key])
        if set_context_mode is not None:
            intent.setdefault('context_mode', set_context_mode)
        if last_record is not None and new_record is not None:
            source_config = last_record / 'experiment-config.json'
            target_config = new_record / 'experiment-config.json'
            if source_config.exists() and not target_config.exists():
                target_config.write_bytes(c.regular(source_config).read_bytes())
                target_config.chmod(0o400)
        narrow = True
    if narrow and last_record is not None:
        intent['scope_source_ref'] = copy.deepcopy(original.get('scope_source_ref')) or c.record_ref(last_record / 'native-intent.json')
    handoff=_pending_consultation_handoff(original,source_outcome)
    if handoff is not None and intent.get('context_mode',set_context_mode)!='new_context':
        intent['worker_continuation']=copy.deepcopy(handoff)
    return narrow


def _completed_work_request(root, step, record, source_attempt, prior_intents, *, inventory, outcome, settings):
    """Only the existing exact W delivery contract can reopen completed work."""
    from . import author_closeout
    if inventory is None:return None
    job = inventory.job
    if job['step'] != step:
        raise ValueError('Current inventory belongs to another task')
    if (job['role'] != 'W' or job.get('formal_review') or job.get('final_only')
            or job.get('purpose') == 'closeout'
            or any(author_closeout.author_intent(item) for item in prior_intents)
            or not (record / 'work-evidence.json').exists() or (record / 'stage-end.json').exists()):
        return None
    from . import worker_delivery
    if not worker_delivery.repair_applicable(job):return None
    if (outcome.get('returncode') != 0 or outcome.get('stop_reason')
            or outcome.get('output_status') == 'missing'
            or outcome.get('usage', {}).get('unknown_steps') and not budget.native_completion_known(
                outcome, settings, job=job)):
        return None
    try:
        science = c.science_payload(record / 'science-output.json', 'W', job.get('handoff_protocol', 1),
            **c.response_options(job))
        # A valid continuation fragment retains its original fragment route.
        if science.get('stage_intent') in {'continue','handoff','revise_h','review'}:return None
        delivery=worker_delivery.assessment(root,job,science,record,inventory=inventory,source_attempt=source_attempt)
        if delivery['status']!='incomplete':
            return None
        worker_delivery.require_output_clarification(science,delivery)
        request = output_request(root, step, record,inventory=inventory, source_attempt=source_attempt, verify_task=False)
    except OutputRepairRequired:
        return None
    return request if request['code'] == 'worker_delivery_incomplete' else None


def _automatic_inputs(root, step):
    job, policy, head = _step_job_policy(root, step)
    paths, prior_intents = [], []
    for path, intent in execution.accepted_intents_from_facts(root,step,job=job,base=head.base,
            policy=policy,head=head,task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json')):
        paths.append(path)
        prior_intents.append(intent)
    if not paths:
        raise ResumeUnavailable('automatic_recovery_original_not_accepted')
    return paths, prior_intents, job, policy


def automatic_decision(root, step, *, inventory=None):
    """One read-only arbiter; existing successful repair/fragment paths win."""
    root = Path(root)
    return _automatic_decision(root, step, *_automatic_inputs(root, step), inventory=inventory)


def _automatic_decision(root, step, paths, prior_intents, job, policy, *, inventory):
    from . import author_closeout, backends, native_recovery
    last = paths[-1]
    original = prior_intents[-1]
    used = native_recovery.counters(prior_intents)
    context_reset_used = any(item.get('context_reason') in {
        'automatic_turn_stalled', 'automatic_context_poisoned'} for item in prior_intents)
    base = dict(action='none', reason='automatic_recovery_disabled', source_attempt=len(paths)-1,
        source_record=str(last), delay_seconds=0., retry_after_seconds=None, counters=used)
    settings = _step_settings(root, step, policy=policy, job=job)
    supplied = (settings.get('resume_policy') or {}).get('automatic_recovery')
    if supplied is None:return base
    limits = native_recovery.policy(supplied)
    if not limits['enabled']:return base
    def stop(reason):return dict(base, action='stop', reason=reason)
    if (execution.origin(root, step) / 'result-identity.json').exists():
        return dict(base, reason='automatic_recovery_stage_sealed')
    from . import managed_wait
    if not (last / 'native-outcome.json').exists():
        return dict(base, reason='automatic_recovery_original_not_terminal')
    if (last / managed_wait.NAME).exists():
        managed_wait.validate(root,job,last)
        return dict(base, reason='automatic_recovery_original_not_terminal')
    outcome = c.native_outcome(last)
    report_missing = native_recovery.completed_report_missing(outcome)
    completed = outcome.get('terminal_observed') is True and not report_missing
    if not completed and native_recovery.provider_quota_exhausted(outcome.get('native_failure')):
        return stop('provider_quota_exhausted')
    work_request = None
    if completed:
        work_request = _completed_work_request(root, step, last, len(paths)-1,
            prior_intents,inventory=inventory,outcome=outcome,settings=settings)
        if work_request is None:return dict(base, reason='automatic_recovery_completed_turn')
        if checkpoint.enabled_for_policy(job,settings=policy):
            review=fragment_review(root,job)
            if review['requested'] and review['enforced']:
                return dict(base, reason='worker_fragment_review_requested')
    format_outcome = (_format_source_from_facts(last, policy=settings, intent=original, outcome=outcome)
        if not completed and not report_missing and (last / 'native.jsonl').exists() else None)
    if author_closeout.author_intent(original):
        try:
            author_closeout.validate_intent(root, job, original)
        except (OSError, ValueError, KeyError, TypeError):
            return stop('automatic_recovery_special_scope_unavailable')
    if not completed and (original.get('output_repair') is not None or original.get('work_repair') is not None):
        if not _valid_inherited_repair(root, step, paths, original, prior_intents=prior_intents):
            return stop('automatic_recovery_special_scope_unavailable')
    boundary, same_scope = _final_boundary_same_scope(root, step, job, original)
    if boundary and not same_scope:
        return stop('automatic_recovery_final_boundary')
    if report_missing and (same_scope or original.get('output_repair') is not None):
        return dict(base, reason='automatic_recovery_completed_turn')
    if (root / 'pause.request').exists():return stop('worker_resume_paused_or_closeout')
    from . import correction
    if correction.gate(root, step - 1) is not None:return stop('worker_resume_correction_paused')
    if outcome.get('stop_reason') not in {None, 'native_failure_event'}:
        return stop(outcome['stop_reason'])
    backend = backends.selected(settings)
    if backend.recovery_capability('automatic_recovery').get('status') != 'supported':return stop('automatic_recovery_unsupported_backend')
    if outcome.get('cleanup') != 'observed_group_cleaned':return stop('automatic_recovery_cleanup_unknown')
    binding = execution.identity_from_chain(root, step, paths, len(paths)-1)
    for name in ('runner-process.json', 'native-process.json'):
        receipt = c.read(c.regular(last / name))
        if (receipt.get('task_ref') != binding
                or not isinstance(receipt.get('boot_id'), str) or not receipt['boot_id']
                or any(type(receipt.get(key)) is not int or receipt[key] <= 0
                    for key in ('pid','start_ticks','pgid','sid','ppid'))
                or c.record_ref(last / name) != outcome.get('execution_processes', {}).get(name)):
            raise ValueError('Automatic recovery original process identity changed')
        if runtime.process_matches(receipt, binding):return dict(base, reason='worker_resume_original_running')
    outcome = format_outcome or _automatic_source_from_facts(last, policy=settings, intent=original, outcome=outcome)
    diag = native_usage.transport_diagnostic(outcome.get('technical_diagnostic'))
    if diag is not None and diag['original_call_state'] == 'unknown':
        return stop('automatic_recovery_original_call_unknown')
    reset_reason = native_recovery.context_reset_reason(outcome)
    if reset_reason is not None and (diag is None or diag['original_call_state'] != 'terminal'):
        return stop('automatic_recovery_original_call_unknown')
    try:_automatic_session(root, step, original, outcome, settings);available = True
    except ResumeUnavailable:available = False
    new_context_ok = (True if available and reset_reason is None
        else _automatic_new_context_scope(job, original, root=root, paths=paths, settings=settings,
            final_boundary=(boundary, same_scope)))
    if format_outcome is not None and reset_reason is None:
        decided = native_recovery.format_decision(limits, used, session_available=available,
            already_fallback=any((item.get('automatic_recovery') or {}).get('format_fallback')
                for item in prior_intents))
        if decided.get('action') == 'retry' and decided.get('startup_retry') and not new_context_ok:
            return stop('automatic_recovery_session_unavailable')
        return dict(base, **decided)
    if work_request is not None:
        decided = native_recovery.work_decision(limits, used, session_available=available)
        if decided.get('action') in {'continue', 'retry'} and decided.get('startup_retry') and not new_context_ok:
            return stop('automatic_recovery_session_unavailable')
        return dict(base, **decided, work_repair=work_request)
    decided = native_recovery.decision(outcome, limits, used, session_available=available,
        activity_observed=outcome.get('native_activity_observed', False),
        jitter=((len(paths) * 37 % 101) / 50. - 1),
        new_context_available=(not available or reset_reason is not None) and new_context_ok,
        context_reset_used=context_reset_used)
    if decided.get('action') in {'continue', 'retry'} and decided.get('startup_retry') and not new_context_ok:
        return stop('automatic_recovery_session_unavailable')
    return dict(base, **decided)


def _automatic_new_context_scope(job, original, *, root=None, paths=None, settings=None, final_boundary=None):
    """The explicit new-context reentry scope, verified against public inputs."""
    from . import author_closeout
    if not isinstance(original.get('budget_slice'), dict):
        return False
    if root is not None:
        boundary, same_scope = (final_boundary if final_boundary is not None
            else _final_boundary_same_scope(root, job['step'], job, original))
        if boundary and not same_scope:
            return False
    if author_closeout.author_intent(original):
        if root is None:
            return False
        try:
            author_closeout.validate_intent(root, job, original)
        except (OSError, ValueError, KeyError, TypeError):
            return False
    if original.get('output_repair') is not None or original.get('work_repair') is not None:
        if root is None or paths is None:
            return False
        if _repair_source_projection_spec(root, job['step'], paths, original, settings=settings) is None:
            return False
    return True


def validate_automatic(root, step, intent, *, prior_record=None, prior_intents=None, inventory=None,
        accepted_intent=None, settings=None, job=None, final_boundary=None, author_verified=None,
        repair_projection=_UNSET, check_current_session=True):
    from . import author_closeout, native_recovery
    if accepted_intent is not None and intent != accepted_intent:
        raise ValueError('Automatic recovery changed its accepted original intent')
    if not check_current_session and accepted_intent is None:
        raise ValueError('Historical automatic recovery requires its exact accepted original intent')
    request = intent.get('automatic_recovery')
    settings = _step_settings(root, step, policy=settings, job=job)
    supplied = (settings.get('resume_policy') or {}).get('automatic_recovery')
    if supplied is None:raise ValueError('Automatic recovery has no independent authorization')
    limits = native_recovery.policy(supplied)
    prior_paths = None
    if prior_record is None:
        chain = execution.records(root, step)
        prior_paths = chain[:intent['attempt']]
        prior_record = chain[intent['attempt']-1]
        prior_intents = [c.read(c.regular(path / 'native-intent.json')) for path in prior_paths]
    if prior_intents is None:raise ValueError('Automatic recovery requires its exact prior attempt chain')
    format_fallback = isinstance(request,dict) and request.get('format_fallback') is True
    if isinstance(request,dict) and 'format_fallback' in request and not format_fallback:
        raise ValueError('Automatic format fallback marker changed')
    outcome = (format_source(root, step, prior_record) if format_fallback else
        automatic_source(root, step, prior_record))
    if outcome is None:raise ValueError('Automatic format fallback has no positive original rejection')
    if job is None:
        job = c.read(c.regular(Path(root) / 'jobs' / f'{step:03d}.json'))
    prior_intent = prior_intents[-1]
    _validate_consultation_handoff(prior_intent,intent,outcome,accepted_intent=accepted_intent)
    boundary, same_scope = (final_boundary if final_boundary is not None
        else _final_boundary_same_scope(root, step, job, prior_intent))
    if boundary and not same_scope:
        raise ValueError('Automatic recovery source is outside the active final boundary')
    report_missing = native_recovery.completed_report_missing(outcome)
    if report_missing and (same_scope or prior_intent.get('output_repair') is not None):
        raise ValueError('Automatic recovery source is not an eligible unfinished task')
    first = execution.origin(root, step)
    if prior_paths is None:
        prior_paths = [first] if len(prior_intents) == 1 and prior_record == first else [
            first, *(first / 'continuations' / f'{i:03d}' for i in range(1, len(prior_intents)))]
        if len(prior_paths) != len(prior_intents) or prior_paths[-1] != prior_record:
            prior_paths = execution.records(root, step)[:len(prior_intents)]
    completed = outcome.get('terminal_observed') is True and not report_missing
    work_request = None
    if completed and intent.get('work_repair') is not None:
        work_request = _accepted_repair_request(root, step, intent, prior_record)
        if work_request is None:
            work_request = _completed_work_request(root, step, prior_record, intent['attempt']-1, prior_intents,
                inventory=inventory, outcome=outcome, settings=settings)
        if work_request is None or (prior_record / 'stage-end.json').exists() or any(author_closeout.author_intent(item) for item in prior_intents):
            raise ValueError('Automatic work recovery cannot reopen a closed or special task')
        if intent.get('work_repair') != work_request or intent.get('output_repair') is not None:
            raise ValueError('Automatic work recovery differs from its exact original delivery failure')
        if intent.get('execution_wake') is not None or 'scope_source_ref' in intent:
            raise ValueError('Automatic work recovery changed its exact original scope')
    else:
        if completed:
            raise ValueError('Automatic recovery source is not an eligible unfinished task')
        if not format_fallback and not native_recovery.recoverable_source(outcome):
            raise ValueError('Automatic recovery source is not an eligible unfinished task')
        narrow = False
        if author_closeout.author_intent(prior_intent):
            narrow = True
            if not author_closeout.author_intent(intent):
                raise ValueError('Automatic recovery lost its exact author closeout scope')
            if author_verified is not None:
                author_closeout._validate_verified_intent(root, job, intent, author_verified)
            else:
                author_closeout.validate_intent(root, job, intent)
            for key in _AUTHOR_SCOPE_FIELDS:
                if intent.get(key) != prior_intent.get(key):
                    raise ValueError('Automatic recovery changed its exact author closeout scope')
        elif author_closeout.author_intent(intent):
            raise ValueError('Automatic recovery cannot acquire author closeout scope')
        if prior_intent.get('output_repair') is not None or prior_intent.get('work_repair') is not None:
            narrow = True
            if not _valid_inherited_repair(root, step, prior_paths, prior_intent, prior_intents=prior_intents):
                raise ValueError('Automatic recovery repair source is unavailable')
            if intent.get('output_repair') != prior_intent.get('output_repair') or intent.get('work_repair') != prior_intent.get('work_repair'):
                raise ValueError('Automatic recovery changed its exact repair scope')
        elif intent.get('output_repair') is not None or intent.get('work_repair') is not None:
            raise ValueError('Automatic recovery cannot invent a repair scope')
        if prior_intent.get('execution_wake') is not None:
            narrow = True
            if intent.get('execution_wake') != prior_intent['execution_wake']:
                raise ValueError('Automatic recovery changed its exact execution wake scope')
        elif intent.get('execution_wake') is not None:
            raise ValueError('Automatic recovery cannot invent an execution wake scope')
        if narrow:
            expected_scope = prior_intent.get('scope_source_ref') or dict(path=str(prior_record / 'native-intent.json'))
            if intent.get('scope_source_ref') != expected_scope:
                raise ValueError('Automatic recovery changed its exact narrow scope source')
        elif 'scope_source_ref' in intent:
            raise ValueError('Ordinary automatic recovery cannot bind a narrow scope source')
    used = native_recovery.counters(prior_intents)
    context_reset_used = any(item.get('context_reason') in native_recovery.AUTOMATIC_CONTEXT_RESET_REASONS
        for item in prior_intents)
    is_auto_new_context = (intent.get('continuation_kind') == 'reentry'
        and intent.get('context_mode') == 'new_context' and intent.get('recovery_new_context') is True)
    new_context_available = (is_auto_new_context and _automatic_new_context_scope(job, prior_intent,
        root=root, paths=prior_paths, settings=settings, final_boundary=(boundary, same_scope)))
    if work_request is not None:
        if check_current_session and intent != accepted_intent:
            try:_automatic_session(root,step,prior_intent,outcome,settings);available=True
            except ResumeUnavailable:available=False
        else:
            available=bool(intent.get('session'))
        expected = native_recovery.work_decision(limits, used, session_available=available)
    elif format_fallback:
        diag = native_usage.transport_diagnostic(outcome.get('technical_diagnostic'))
        if (native_recovery.context_reset_reason(outcome) is not None
                or diag is not None and diag['original_call_state'] == 'unknown'):
            raise ValueError('Automatic recovery differs from its original bounded failure')
        if intent == accepted_intent:
            # This exact admission already bound its session availability.
            # Re-arbitrating after mutable session cleanup would replace its
            # accepted request before the launch-boundary check can stop it.
            available=bool(intent.get('session'))
        else:
            try:_automatic_session(root,step,prior_intent,outcome,settings);available=True
            except ResumeUnavailable:available=False
        expected = native_recovery.format_decision(limits, used, session_available=available,
            already_fallback=any((item.get('automatic_recovery') or {}).get('format_fallback') for item in prior_intents))
    else:
        if check_current_session and intent != accepted_intent:
            try:_automatic_session(root,step,prior_intent,outcome,settings);available=True
            except ResumeUnavailable:available=False
        else:
            available=bool(intent.get('session'))
        reset_reason = native_recovery.context_reset_reason(outcome)
        expected = native_recovery.decision(outcome, limits, used,
            session_available=available, activity_observed=outcome.get('native_activity_observed', False),
            jitter=((intent['attempt'] * 37 % 101) / 50. - 1),
            new_context_available=(not available or reset_reason is not None) and new_context_available,
            context_reset_used=context_reset_used)
        if (expected['reason']=='provider_quota_exhausted' and intent==accepted_intent
                and intent.get('session')):
            # A new admission stops above. An exact ledger original retains
            # its former same-session grant and consumed accounting.
            expected=dict(action='retry',reason='native_permanent',startup_retry=False)
    if (not isinstance(request, dict) or expected['action'] not in {'continue','retry'}
            or any(request.get(key) != expected.get(key) for key in ('action','reason','startup_retry'))
            or request.get('source_attempt') != intent['attempt']-1
            or request.get('counters') != used
            or type(request.get('wait_seconds')) not in (int, float)
            or not 0 <= request['wait_seconds'] <= limits['max_wait_seconds'] - used['wait_seconds']):
        raise ValueError('Automatic recovery differs from its original bounded failure')
    if expected.get('new_context') is not None:
        if (not is_auto_new_context or intent.get('context_reason') != expected['new_context']
                or intent.get('session') is not None):
            raise ValueError('Automatic new-context reentry changed its original scope')
    if request['startup_retry'] or expected.get('new_context') is not None:
        if intent.get('session') is not None:raise ValueError('Unaccepted startup retry cannot acquire a session')
        legacy_startup = (request['startup_retry'] and intent == accepted_intent and 'context_mode' not in intent
            and 'native_home' not in intent and 'science_resume' not in intent)
        if not legacy_startup:
            if intent.get('context_mode') != 'new_context':
                raise ValueError('Unaccepted startup retry changed its exact context mode')
            policy = settings.get('resume_policy') or {}
            legacy_home = (str(execution.home_from_intent(root, step, intent=prior_intent, policy=policy, settings=settings))
                if intent == accepted_intent else None)
            if not execution.fresh_context_home_matches(root, step, intent, policy=policy,
                    legacy_retained_home=legacy_home):
                raise ValueError('Automatic startup retry changed its exact native home')
            saved_ckpt = None if author_closeout.author_intent(prior_intent) else stopped_checkpoint(prior_record)
            _validate_new_context_brief(intent, saved_ckpt, accepted_intent=accepted_intent)
            if intent.get('output_repair') is not None or intent.get('work_repair') is not None:
                if repair_projection is not _UNSET:
                    expected_proj=repair_projection
                elif (intent==accepted_intent
                        and (intent.get('repair_source_projection') or {}).get('status')=='source_unavailable'):
                    expected_proj=_missing_repair_source_projection(
                        (intent.get('work_repair') or intent['output_repair'])['source_attempt'])[0]
                else:
                    expected_proj = _repair_source_projection_spec(root, step, prior_paths, intent, settings=settings)
                if expected_proj is None or intent.get('repair_source_projection') != expected_proj:
                    raise ValueError('New-context repair automatic recovery changed its exact public source projection')
            elif 'repair_source_projection' in intent:
                raise ValueError('Ordinary automatic startup retry cannot bind a repair source projection')
    else:
        if 'repair_source_projection' in intent:
            raise ValueError('Same-session automatic recovery cannot bind a repair source projection')
        if check_current_session:
            expected_session=_automatic_session(root, step, prior_intent, outcome, settings)
        else:
            from . import backends
            expected_session=_accepted_automatic_session(outcome,original=prior_intent,
                backend=backends.selected(backends.role_settings(settings, job=job)),intent=intent)
        if intent.get('session') != expected_session:
            raise ValueError('Automatic recovery changed its original session')


def automatic_start(root, step, decision, *, inventory=None, recovery_wait=None):
    with budget._operator_writer(root):
        return _automatic_start_locked(root, step, decision, inventory=inventory,recovery_wait=recovery_wait)


def _automatic_start_locked(root, step, decision, *, inventory=None, recovery_wait=None):
    """Accept one replacement under the existing owner/controller writer."""
    from . import author_closeout, native_recovery, profiles
    root = Path(root)
    paths, prior_intents, retained, settings = _automatic_inputs(root, step)
    current = _automatic_decision(root, step, paths, prior_intents, retained, settings, inventory=inventory)
    if current != decision or current['action'] not in {'continue','retry'}:
        raise ResumeUnavailable('automatic_recovery_decision_stale')
    role_settings = _step_settings(root, step, policy=settings, job=retained)
    if current.get('new_context') is None:_launcher_limits(role_settings)
    job = _task_view(root, step, inventory, retained)
    if inventory is None:
        from . import handoff_state
        job = handoff_state.material_inputs(root,job,sources={})
    last = paths[-1]
    from . import fork_runtime
    if any((execution.origin(root, later) / 'native-intent.json').exists()
            for later in fork_runtime.local_steps(root, include_native=True) if later > step):
        raise ResumeUnavailable('worker_resume_successor_present')
    waited = (recovery_wait or {}).get('waited_seconds', 0.)
    limits = native_recovery.policy(role_settings['resume_policy']['automatic_recovery'])
    if (type(waited) not in (int, float) or not 0 <= waited <= limits['max_wait_seconds']-current['counters']['wait_seconds']):
        raise ResumeUnavailable('automatic_recovery_wait_limit')
    if current['delay_seconds'] and recovery_wait is None:
        raise ResumeUnavailable('automatic_recovery_wait_required')
    request = {key:current[key] for key in ('action','reason','source_attempt','counters','startup_retry')}
    if current.get('format_fallback') is True:request['format_fallback'] = True
    request['wait_seconds'] = waited
    if recovery_wait is not None:
        state_path = last / 'automatic-recovery.json'
        state = c.read(c.regular(state_path))
        if (recovery_wait.get('record_ref') != c.record_ref(state_path)
                or state.get('local_wait_seconds') != waited or state.get('status') != 'ready'):
            raise ValueError('Automatic recovery wait differs from its durable original')
        request['wait_record'] = recovery_wait['record_ref']
    if current.get('new_context') is not None:
        # The original session cannot resume. Reuse the explicit new-context
        # reentry owner; this request spends the same automatic attempt limits.
        return _reenter_locked(root, step, explicit=True, expected_attempt=len(paths)-1,
            native_intent_ref=dict(path=str(last / 'native-intent.json')), new_context=True,
            automatic=request, context_reason=current['new_context'], inventory=inventory, job=job)
    original = prior_intents[-1]
    source_outcome=c.native_outcome(last)
    projection_spec = None
    if request['startup_retry']:
        repair_source = (dict(work_repair=current['work_repair'])
            if current.get('work_repair') is not None else original)
        if repair_source.get('output_repair') is not None or repair_source.get('work_repair') is not None:
            projection_spec, _ = _acquire_repair_source_projection(root, step, paths, repair_source, settings=settings)
            if projection_spec is None:
                raise ResumeUnavailable('worker_resume_repair_source_unavailable')
    budget.transition(root, 'advance', 'accepted_automatic_recovery')
    anchor = budget.accept_continuation(root, job, paths, automatic_recovery=current,inventory=inventory)
    binding = profiles.binding(settings, job)
    profiles.validate_intent(settings, job, prior_intents[0])
    number = len(paths)
    record = execution.origin(root, step) / 'continuations' / f'{number:03d}'
    record.mkdir(parents=True, exist_ok=True)
    intent = dict(step=step, attempt=number, continuation_kind='automatic_recovery',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **binding,
        task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
        root_intent_ref=c.record_ref(paths[0] / 'native-intent.json'), previous=execution.proof(last),
        budget_slice=anchor, automatic_recovery=request)
    if current.get('work_repair') is not None:
        intent['work_repair'] = current['work_repair']
    _propagate_narrow_scope(original, intent, last_record=last, new_record=record,
        set_context_mode=('new_context' if request['startup_retry'] else 'same_session'),
        inherit_repairs=(current.get('work_repair') is None),source_outcome=source_outcome)
    if request['startup_retry']:
        intent['context_mode'] = 'new_context'
        stopped = None if author_closeout.author_intent(original) else stopped_checkpoint(last)
        intent['science_resume'] = new_context_brief(stopped)
        if projection_spec is not None:
            intent['repair_source_projection'] = projection_spec
        intent.update(execution.fresh_context_home(root, step, number,
            policy=role_settings.get('resume_policy') or {}))
    if not request['startup_retry']:
        intent['session'] = _automatic_session_from_facts(root,step,source_outcome,original=original,policy=role_settings)
    validate_automatic(root, step, intent, prior_record=last,
        prior_intents=prior_intents, inventory=inventory,
        settings=role_settings, job=job, repair_projection=(projection_spec if request['startup_retry'] else _UNSET))
    from . import accepted_budget
    accepted_budget.accept_native(root,step,record,intent)
    runtime.start(root, step, number)
    return intent


def policy(value, launcher, *, backend=None):
    required={'max_attempts','protocol','usage_scope'}
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value)-required-{'output_repair','output_only','execution_wake','native_home','automatic_recovery'}
            or type(value['max_attempts']) is not int or not 1 <= value['max_attempts'] <= 2
            or ('output_repair' in value and type(value['output_repair']) is not bool)
            or ('execution_wake' in value and type(value['execution_wake']) is not bool)
            or ('output_only' in value and (type(value['output_only']) is not bool
                or value['output_only'] and not value.get('output_repair',False)))
            or ('native_home' in value and (not value.get('output_only') or not isinstance(value['native_home'],str)
                or not Path(value['native_home']).is_absolute() or Path(value['native_home']).resolve()!=Path(value['native_home'])))):
        raise ValueError('Resume requires explicit finite attempts and qualified turn-scoped launcher protocol')
    from . import backends
    backends.selected(dict(native_backend=backends.DEFAULT_BACKEND if backend is None else backend,
        native_launcher_argv=launcher)).validate_resume_policy(value)
    if not launcher or not Path(launcher[0]).is_absolute() or not Path(launcher[0]).is_file():
        raise ValueError('Resume requires an exact frozen executable, never PATH selection')
    files = []
    for argument in launcher:
        path = Path(argument).absolute()
        if path.is_file():
            original = c.regular(path.resolve())
            files.append(dict(invoked_path=str(path), path=str(original)))
    if not files:raise ValueError('Resume-capable launcher originals must be frozen')
    result = dict(value, launcher_files=files)
    if 'automatic_recovery' in value:
        from . import native_recovery
        result['automatic_recovery'] = native_recovery.policy(value['automatic_recovery'])
    return result


def validate_launcher(root, step=None):
    settings = _step_settings(root, step) if step is not None else configuration_updates.current(root)
    return _launcher_limits(settings)


def _launcher_limits(settings):
    from . import backends
    if backends.selected(settings).recovery_capability('resume').get('status') != 'supported':
        raise ResumeUnavailable('worker_resume_unsupported_backend')
    limits = settings.get('resume_policy')
    if limits is None:raise ResumeUnavailable('worker_resume_unsupported')
    # Historical resolve targets identify preparation inputs, not backend
    # compatibility. The selected invocation still performs real preflight.
    return limits


def wake_allowed(limits):
    """Execution completion has its own opt-in, separate from JSON repair."""
    return limits is not None and limits.get('execution_wake', not limits.get('output_only', False)) is True


def validate_wake_policy(root, step):
    limits = validate_launcher(root, step)
    if not wake_allowed(limits):
        raise ResumeUnavailable('worker_execution_wake_unauthorized')
    return limits



def validate_task(root, step, *, inventory=None):
    retained = c.read(c.regular(root / 'jobs' / f'{step:03d}.json'))
    return _task_view(root,step,inventory,retained)


def _task_view(root,step,inventory,retained):
    job = retained
    if inventory is not None:
        if c.job_record(inventory.job)!=retained or inventory.job['step']!=step:
            raise ValueError('Current inventory belongs to another task')
        job = inventory.job
    c.require_task_view_version(job)
    # This is the original call's frozen transport input. Rebuilding it with a
    # later scientific contract would change a retained task during recovery.
    c.regular(execution.origin(root, step) / 'science-result.schema.json', limit=None)
    return job

def validate_session_header(line, thread, workspace):
    event = json.loads(line)
    if (not isinstance(event,dict) or not isinstance(event.get('payload'),dict)
            or event.get('type') != 'session_meta' or event.get('payload', {}).get('id') != thread
            or event['payload'].get('cwd') != str(workspace)):
        raise ValueError('Native session identity or workspace changed')


def _interrupted_session_facts(root, step, record):
    """Acquire exact retained hook facts; absence of an outcome stays absent."""
    intent=c.read(c.regular(record/'native-intent.json'))
    snapshot=record/'usage-observation.json'
    try:observation=native_usage.read_observation(snapshot) or {}
    except native_usage.MetadataUnavailable as error:
        raise ResumeUnavailable('worker_resume_metadata_unavailable') from error
    value=observation.get('session_binding') or intent.get('session')
    if not isinstance(value,dict):
        raise ResumeUnavailable('worker_resume_metadata_unavailable')
    thread=value.get('thread_id')
    if not isinstance(thread,str) or not thread:
        raise ResumeUnavailable('worker_resume_thread_unavailable')
    events=[]
    stream=record/'native.jsonl'
    if stream.exists():
        # Only the original owner's bounded native event prefix is inspected.
        # Arbitrary tool-input arrays and non-event JSON cannot bind a session.
        with c.regular(stream).open('rb') as source:
            prefix=source.read(1024*1024)
        for line in prefix.splitlines():
            try:raw=json.loads(line)
            except (ValueError,UnicodeError,RecursionError):continue
            if not isinstance(raw,dict) or not isinstance(raw.get('type'),str):continue
            events.append(raw)
    return dict(session=value,thread=thread,home=value.get('home'),
        thread_event=value.get('thread_event'),events=events)


def _outcome_session_facts(outcome):
    """Project the owner's accepted outcome without reopening its original."""
    identity=outcome.get('native_identity') or {}
    return dict(session=identity.get('session'),thread=outcome.get('thread_id'),
        home=identity.get('home'),thread_event=outcome.get('native_thread_event'))


def session(root, step, record, *, home=None, session_path=None, identity_proof=False):
    """Retain exact hook/session metadata; the transcript is an opaque original."""
    from . import backends
    from .native_usage import MetadataUnavailable
    backend=backends.selected(_step_settings(root, step))
    if backend.recovery_capability('resume').get('status') != 'supported':
        raise ResumeUnavailable('worker_resume_unsupported_backend')
    if (record/'native-outcome.json').exists():
        facts=_outcome_session_facts(c.native_outcome(record))
    else:
        facts=_interrupted_session_facts(root,step,record)
    return _session_from_facts(root,step,facts,backend=backend,home=home,
        session_path=session_path,identity_proof=identity_proof)


def _session_from_facts(root, step, facts, *, backend, home, session_path, identity_proof):
    from .native_usage import MetadataUnavailable
    thread = facts['thread']
    value = facts['session']
    if not isinstance(value, dict):
        raise ResumeUnavailable('worker_resume_metadata_unavailable')
    if thread is None or value.get('thread_id') != thread:
        raise ResumeUnavailable('worker_resume_thread_unavailable')
    actual_home = home if home is not None else facts['home']
    if actual_home is None:
        raise ResumeUnavailable('worker_resume_metadata_unavailable')
    if session_path is not None and str(session_path) != value.get('path'):
        raise ValueError('Native session original path changed')
    try:
        backend.validate_resume_session(value,c.workspace(root, step),actual_home)
        thread_event=facts['thread_event']
        if thread_event is None:
            for event in facts.get('events',[]):
                try:backend.validate_session_event(event,thread)
                except (ValueError,TypeError,KeyError,IndexError,AttributeError):continue
                thread_event=event;break
        if thread_event is None:
            raise ResumeUnavailable('worker_resume_thread_unavailable')
        backend.validate_session_event(thread_event,thread)
    except ResumeUnavailable:
        raise
    except (MetadataUnavailable, OSError, ValueError) as error:
        raise ResumeUnavailable('worker_resume_metadata_unavailable') from error
    return dict(value, **(dict(thread_event=thread_event) if identity_proof else {}))


def interruption(root, job, record):
    """Retain observed consumption at reentry, without inventing an outcome."""
    saved = c.read(c.regular(record / 'interruption.json'))
    binding = (c.record_ref(root / 'jobs' / f'{job["step"]:03d}.json')
               if record == execution.origin(root, job['step']) else c.record_ref(record / 'native-intent.json'))
    if (saved.get('task_ref') != c.record_ref(root / 'jobs' / f'{job["step"]:03d}.json')
            or saved.get('intent_ref') != c.record_ref(record / 'native-intent.json')
            or type(saved.get('advance_seconds')) not in (int, float)):
        raise ValueError('Interrupted original identity changed')
    proof=saved.get('stop_proof')
    if proof is not None and (not isinstance(proof,dict) or proof.get('status')!='stopped'
            or proof.get('kind') not in {'boot_changed','same_boot_stopped','owner_cleanup'}
            or proof.get('groups_absent') is not True
            or proof.get('boot_id') != saved.get('stamp',{}).get('boot_id')
            or not isinstance(proof.get('processes'),dict) or not isinstance(proof.get('observed'),dict)
            or proof.get('kind')!='owner_cleanup' and not {'runner-process.json','native-process.json'} <= set(proof['processes'])):
        raise ValueError('Interrupted original stop proof changed')
    if proof is not None and proof['kind']=='owner_cleanup':
        if proof.get('outcome_ref') != dict(path=str(record/'native-outcome.json')):
            raise ValueError('Interrupted cleanup lost its exact original outcome')
        outcome=c.read(c.regular(record/'native-outcome.json'))
        from . import native_recovery
        source=(c.read(c.regular(record/'native-intent.json'))
            if outcome.get('thread_id') is not None and outcome.get('stop_reason') in native_recovery.PRELAUNCH_REASONS
            else None)
        unsubmitted=_owner_unsubmitted_outcome(outcome,intent=source)
        if (outcome.get('cleanup')!='observed_group_cleaned' and not unsubmitted
                or outcome.get('stop_reason')=='cleanup_unknown'
                or outcome.get('returncode')==0 and outcome.get('terminal_observed') is True
                    and not outcome.get('stop_reason') and not native_recovery.completed_report_missing(outcome)):
            raise ValueError('Interrupted cleanup has no qualified failed original')
    retained_meter=saved.get('retained_meter')
    if retained_meter is not None:
        from . import accepted_budget
        accepted=accepted_budget.native_attempt(root,job['step'],record)
        if (accepted is None or accepted.get('status')!='closed' or accepted.get('meter')!=retained_meter
                or saved.get('meter_source')!='accepted_native_terminal'):
            raise ValueError('Interrupted retained billing changed its accepted original')
    names=proof['processes'] if proof is not None else ('runner-process.json','native-process.json')
    for name in names:
        if name not in {'runner-process.json','native-process.json','bridge-process.json','watchdog-process.json'}:
            raise ValueError('Interrupted original process proof changed')
        identity = c.read(c.regular(record / name))
        if (saved.get('processes', {}).get(name) != c.record_ref(record / name)
                or identity.get('task_ref') != binding
                or not isinstance(identity.get('boot_id'), str) or not identity['boot_id']
                or proof is None and identity['boot_id'] == saved.get('stamp', {}).get('boot_id')
                or any(type(identity.get(key)) is not int or identity[key] <= 0
                       for key in ('pid','start_ticks','pgid','sid','ppid'))):
            raise ValueError('Interrupted original process binding changed')
        if proof is not None and (proof['processes'][name] != identity
                or proof['kind']=='boot_changed' and (identity['boot_id']==proof['boot_id']
                    or proof['observed'].get(name)!='previous_boot')
                or proof['kind']=='same_boot_stopped' and (identity['boot_id']!=proof['boot_id']
                    or proof['observed'].get(name) not in {'absent','reused','zombie','dead'})
                or proof['kind']=='owner_cleanup' and (proof['observed'].get(name) not in
                    {'previous_boot','absent','reused','zombie','dead'} or
                    (proof['observed'].get(name)=='previous_boot') != (identity['boot_id']!=proof['boot_id']))):
            raise ValueError('Interrupted original stop observation changed')
    return saved


def stopped_checkpoint(record):
    """The stopped attempt's saved checkpoint, or None when it was never captured."""
    path = Path(record) / 'checkpoint.json'
    return c.read(c.regular(path)) if path.exists() or path.is_symlink() else None


def new_context_brief(saved_checkpoint):
    """The frozen public brief a new native context reads first.

    An absent checkpoint yields the existing explicit unavailable brief; the
    field is never omitted, so no older workspace brief can pass as current.
    """
    return checkpoint.resume(checkpoint=saved_checkpoint or {})


def _validate_new_context_brief(intent, saved_checkpoint, *, accepted_intent=None):
    # Historical accepted intents predate the brief field. Only their exact
    # ledger original permits absence; a new producer must always freeze it.
    if 'science_resume' not in intent and intent == accepted_intent:return
    expected = new_context_brief(saved_checkpoint) if intent.get('context_mode') == 'new_context' else None
    if intent.get('science_resume') != expected:
        raise ValueError('New-context resume brief differs from its stopped original checkpoint')


def _validate_operator_interrupt(outcome, prior, step, original):
    """Bind any retained interrupt witness to the exact accepted attempt."""
    if not isinstance(outcome,dict) or 'operator_interrupt' not in outcome:return
    facts=outcome['operator_interrupt']
    request=facts.get('request') if isinstance(facts,dict) else None
    ref=request.get('native_intent_ref') if isinstance(request,dict) else None
    if (not isinstance(facts,dict) or set(facts)!={'version','position','request'}
            or type(facts['version']) is not int or facts['version']!=1
            or not isinstance(facts['position'],str)
            or facts['position'] not in {'before_native_logs','before_native_launch'}
            or not isinstance(ref,dict) or set(ref)!={'path'}
            or any(type(request.get(key)) is not int for key in ('version','step','attempt'))
            or request!=native.interrupt_binding(Path(prior),step,original.get('attempt',0),original)):
        raise ValueError('Interrupted native outcome changed its exact interrupt request')


def validate_reentry_from_facts(root, job, intent, prior, *, saved, original, settings, source_session,
        accepted_anchor, saved_checkpoint=None, accepted_intent=None, final_boundary=None,
        author_verified=None, prior_paths=None, prior_intents=None, repair_valid=None,
        repair_projection=_UNSET, source_outcome=None):
    """Pure retained reentry validation; the operation owner acquires facts."""
    from . import author_closeout, native_recovery
    _validate_operator_interrupt(source_outcome,prior,job['step'],original)
    _validate_consultation_handoff(original,intent,source_outcome,accepted_intent=accepted_intent)
    anchor = intent.get('budget_slice', {})
    expected = dict(original['budget_slice'], boot_id=anchor.get('boot_id'),
        advance_seconds=saved['advance_seconds'],
        previous_tokens=saved['budget_slice']['observed_tokens'],
        previous_seconds=saved['budget_slice']['advance_seconds'])
    if intent.get('explicit_recovery') is True and isinstance(accepted_anchor,dict):
        expected.update({key:accepted_anchor.get(key) for key in ('boot_id','advance_seconds','shared_limits')})
    from . import backends as _reentry_backends
    role_settings = _reentry_backends.role_settings(settings, job=job)
    home = str(execution.home_from_intent(root, job['step'], intent=original,
        policy=role_settings.get('resume_policy') or {}, settings=role_settings))
    selected = intent.get('session') or {}
    mode=intent.get('context_mode','same_session')
    if (intent.get('interruption') != dict(path=str(prior/'interruption.json'))
            or not isinstance(anchor.get('boot_id'), str) or not anchor['boot_id']
            or anchor != expected or anchor != accepted_anchor or mode not in {'same_session','new_context'}):
        raise ValueError('Reentry changed its original session or consumed budget')
    if intent.get('automatic_recovery') is not None:
        boundary, same_scope = (final_boundary if final_boundary is not None
            else _final_boundary_same_scope(root, job['step'], job, original))
        if boundary and not same_scope:
            raise ValueError('Automatic reentry source is outside the active final boundary')
    is_author = author_closeout.author_intent(original)
    narrow = False
    if is_author:
        narrow = True
        if not author_closeout.author_intent(intent):
            raise ValueError('Reentry lost its exact author closeout scope')
        if author_verified is not None:
            author_closeout._validate_verified_intent(root, job, intent, author_verified)
        for key in _AUTHOR_SCOPE_FIELDS:
            if intent.get(key) != original.get(key):
                raise ValueError('Reentry changed its exact author closeout scope')
    elif author_closeout.author_intent(intent):
        raise ValueError('Reentry cannot acquire author closeout scope')
    if original.get('output_repair') is not None or original.get('work_repair') is not None:
        narrow = True
        if prior_paths is None:
            first = execution.origin(root, job['step'])
            attempt = intent.get('attempt')
            prior_paths = ([first] if attempt == 1 and prior == first else
                [first, *(first / 'continuations' / f'{i:03d}' for i in range(1, attempt))]
                if type(attempt) is int and attempt >= 1 else [])
            if len(prior_paths) != attempt or prior_paths[-1] != prior:
                prior_paths = execution.records(root, job['step'])[:attempt]
        inherited_ok = (repair_valid if repair_valid is not None
            else _valid_inherited_repair(root, job['step'], prior_paths, original, prior_intents=prior_intents))
        if not inherited_ok:
            raise ValueError('Reentry repair source is unavailable')
        if intent.get('output_repair') != original.get('output_repair') or intent.get('work_repair') != original.get('work_repair'):
            raise ValueError('Reentry changed its exact repair scope')
        if mode == 'new_context':
            if repair_projection is not _UNSET:
                expected_projection=repair_projection
            elif (intent==accepted_intent
                    and (intent.get('repair_source_projection') or {}).get('status')=='source_unavailable'):
                expected_projection=_missing_repair_source_projection(
                    (original.get('work_repair') or original['output_repair'])['source_attempt'])[0]
            else:
                expected_projection = _repair_source_projection_spec(
                    root, job['step'], prior_paths, original, settings=settings)
            if expected_projection is None or intent.get('repair_source_projection') != expected_projection:
                raise ValueError('New-context repair reentry changed its exact public source projection')
        elif 'repair_source_projection' in intent:
            raise ValueError('Same-session repair reentry cannot bind a new-context projection')
    else:
        if intent.get('output_repair') is not None or intent.get('work_repair') is not None:
            raise ValueError('Reentry cannot invent a repair scope')
        if 'repair_source_projection' in intent:
            raise ValueError('Ordinary reentry cannot bind a repair source projection')
    if original.get('execution_wake') is not None:
        narrow = True
        if intent.get('execution_wake') != original['execution_wake']:
            raise ValueError('Reentry changed its exact execution wake scope')
    elif intent.get('execution_wake') is not None:
        raise ValueError('Reentry cannot invent an execution wake scope')
    if narrow:
        expected_scope = original.get('scope_source_ref') or dict(path=str(prior / 'native-intent.json'))
        if intent.get('scope_source_ref') != expected_scope:
            raise ValueError('Reentry changed its exact narrow scope source')
    elif 'scope_source_ref' in intent:
        raise ValueError('Ordinary reentry cannot bind a narrow scope source')
    if mode=='new_context':
        policy = role_settings.get('resume_policy') or {}
        legacy_home = home if intent == accepted_intent and intent.get('automatic_recovery') is not None else None
        if (intent.get('session') is not None
                or not execution.fresh_context_home_matches(root, job['step'], intent, policy=policy,
                    legacy_retained_home=legacy_home)
                or intent.get('explicit_recovery') is not True):
            raise ValueError('New-context reentry changed its explicit original scope')
    if intent.get('automatic_recovery') is not None:
        reset_outcome = source_outcome
        if reset_outcome is None and ((Path(prior) / 'native-outcome.json').exists()
                or (Path(prior) / 'native-outcome.json').is_symlink()):
            reset_outcome = c.native_outcome(prior)
        expected_reset = (native_recovery.context_reset_reason(reset_outcome)
            if isinstance(reset_outcome, dict) else None)
        if (reset_outcome is None or mode!='new_context'
                or intent.get('context_reason') not in native_recovery.AUTOMATIC_NEW_CONTEXT_REASONS
                or intent.get('recovery_new_context') is not True):
            raise ValueError('Automatic new-context reentry changed its original scope')
        if (intent.get('context_reason') in native_recovery.AUTOMATIC_CONTEXT_RESET_REASONS
                or expected_reset is not None):
            reset_diag = (native_usage.transport_diagnostic(reset_outcome.get('technical_diagnostic'))
                if isinstance(reset_outcome, dict) else None)
            if (reset_outcome is None
                    or expected_reset != intent.get('context_reason')
                    or reset_diag is None or reset_diag['original_call_state'] != 'terminal'):
                raise ValueError('Automatic new-context reentry changed its original scope')
            history = prior_intents
            if history is None:
                if prior_paths is None:
                    first = execution.origin(root, job['step'])
                    attempt = intent.get('attempt')
                    prior_paths = ([first] if attempt == 1 and prior == first else
                        [first, *(first / 'continuations' / f'{i:03d}' for i in range(1, attempt))]
                        if type(attempt) is int and attempt >= 1 else [])
                    if len(prior_paths) != attempt or not prior_paths or prior_paths[-1] != prior:
                        prior_paths = execution.records(root, job['step'])[:attempt]
                        if len(prior_paths) != attempt or not prior_paths or prior_paths[-1] != prior:
                            raise ValueError('Automatic new-context reentry changed its original scope')
                history = [c.read(c.regular(path / 'native-intent.json')) for path in prior_paths]
            if any(item.get('context_reason') in native_recovery.AUTOMATIC_CONTEXT_RESET_REASONS
                    for item in history):
                raise ValueError('Automatic new-context reentry changed its original scope')
    _validate_new_context_brief(intent, None if is_author else saved_checkpoint, accepted_intent=accepted_intent)
    if mode=='new_context':pass
    elif (selected.get('home') != home or not isinstance(source_session,dict) or selected != source_session):
        raise ValueError('Reentry changed its original session')


def validate_reentry(root, job, intent, prior, *, saved, original, settings, source_session, accepted_anchor,
        saved_checkpoint=None, accepted_intent=None):
    """Independent entry point acquiring author facts before pure consumption."""
    from . import author_closeout
    author_verified = (author_closeout.verify_intent(root, job, intent)
        if author_closeout.author_intent(original) else None)
    return validate_reentry_from_facts(root, job, intent, prior, saved=saved, original=original,
        settings=settings, source_session=source_session, accepted_anchor=accepted_anchor,
        saved_checkpoint=saved_checkpoint, accepted_intent=accepted_intent, author_verified=author_verified,
        source_outcome=(c.native_outcome(prior)
            if intent!=accepted_intent and ((Path(prior)/'native-outcome.json').exists()
                or (Path(prior)/'native-outcome.json').is_symlink()) else None))


def reenter(root, step, *, explicit=False, expected_attempt=None, native_intent_ref=None, new_context=False):
    """Resume the original local session after reboot, retaining all old facts."""
    with budget._operator_writer(root):
        return _reenter_locked(root, step,explicit=explicit,expected_attempt=expected_attempt,
            native_intent_ref=native_intent_ref,new_context=new_context)


def _owner_unsubmitted_outcome(outcome, *, intent=None):
    """Consume the native owner's positive non-submission outcome facts."""
    from . import native_recovery
    if native_recovery.attempt_not_submitted(outcome,intent=intent):return True
    return (outcome.get('native_started') is False and outcome.get('cleanup') is None
        and (outcome.get('stop_reason')=='operator_interrupt'
            or outcome.get('stop_reason')=='provider_quota_exhausted'
                and outcome.get('returncode') is None
                and (outcome.get('shared_inputs') or {}).get('enforcement')=='not_started'))


def _owner_interruption_proof(record, binding, outcome, stamp, *, intent=None, accepted_meter=None):
    """Positive original cleanup remains useful when ancillary receipts lack."""
    from . import native_recovery
    quota_refused=native_recovery.quota_launch_refused(outcome,intent=intent)
    from .native_usage import transport_diagnostic
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    stalled=(diagnostic is not None and diagnostic['code']=='native_turn_stalled'
        and native_recovery.context_reset_reason(outcome)=='automatic_turn_stalled')
    if (diagnostic is not None and diagnostic['original_call_state']=='unknown'
            or native_recovery.context_reset_reason(outcome) is not None
                and (diagnostic is None or diagnostic['original_call_state']!='terminal')):
        raise ResumeUnavailable('unexpected_recovery_original_call_unknown')
    prelaunch=native_recovery.attempt_not_submitted(outcome,intent=intent)
    if outcome.get('stop_reason') in native_recovery.PRELAUNCH_REASONS and not prelaunch:
        raise ResumeUnavailable('unexpected_recovery_original_unverified')
    if prelaunch:
        if accepted_meter is not None:
            raise ResumeUnavailable('unexpected_recovery_original_usage_observed')
        if not isinstance(intent,dict):
            raise ResumeUnavailable('unexpected_recovery_original_intent_unavailable')
        _require_empty_prelaunch(outcome,_prelaunch_record_facts(record))
    operator_unsubmitted=(_owner_unsubmitted_outcome(outcome)
        and outcome.get('stop_reason')=='operator_interrupt')
    if (outcome.get('cleanup')!='observed_group_cleaned' and not quota_refused and not prelaunch and not operator_unsubmitted
            or outcome.get('stop_reason')=='cleanup_unknown'):
        raise ResumeUnavailable('unexpected_recovery_cleanup_unconfirmed')
    receipts={}
    for name in ('runner-process.json','native-process.json','bridge-process.json','watchdog-process.json'):
        path=record/name
        try:
            path.lstat()
            receipt=c.read(c.regular(path))
        except FileNotFoundError:continue
        except (OSError,ValueError,TypeError):
            raise ResumeUnavailable('unexpected_recovery_original_process_receipt_unavailable') from None
        if not runtime._bound_group_identity(receipt,binding):
            raise ResumeUnavailable('unexpected_recovery_original_process_identity_invalid')
        receipts[name]=receipt
    if prelaunch and 'runner-process.json' not in receipts:
        raise ResumeUnavailable('unexpected_recovery_original_process_receipt_unavailable')
    if quota_refused and not {'runner-process.json','watchdog-process.json'}<=receipts.keys():
        raise ResumeUnavailable('unexpected_recovery_quota_stop_process_receipt_missing')
    if stalled:
        if not {'runner-process.json','native-process.json'}<=receipts.keys():
            raise ResumeUnavailable('unexpected_recovery_original_process_receipt_unavailable')
        references=outcome.get('execution_processes') or {}
        if not isinstance(references,dict) or any(references.get(name)!=c.record_ref(record/name)
                for name in ('runner-process.json','native-process.json')):
            raise ResumeUnavailable('unexpected_recovery_original_process_identity_invalid')
    observed={}
    if receipts:
        actual=runtime.probe_owned_processes(receipts,binding,current_boot=stamp['boot_id'])
        if actual['status']!='stopped':
            raise ResumeUnavailable('unexpected_recovery_'+actual['reason'])
        observed=actual['observed']
    return dict(status='stopped',kind='owner_cleanup',boot_id=stamp['boot_id'],groups_absent=True,
        processes=receipts,observed=observed,
        outcome_ref=dict(path=str(record/'native-outcome.json')))


def _reenter_locked(root, step, *, explicit=False, expected_attempt=None, native_intent_ref=None, new_context=False,
        automatic=None, context_reason=None, inventory=None, job=None):
    from .protocol import require_current
    require_current(root)
    # Reentry continues an already accepted full task. The policy's output-only
    # restriction still governs new repairs, not this interrupted task.
    if job is None:job = validate_task(root, step,inventory=inventory)
    require_current(root, job)
    paths = execution.records(root, step); prior = paths[-1]
    if explicit:
        if type(expected_attempt) is not int or not 0<=expected_attempt<len(paths):
            raise ResumeUnavailable('unexpected_recovery_exact_attempt_required')
        source=paths[expected_attempt]
        if native_intent_ref != dict(path=str(source/'native-intent.json')):
            raise ResumeUnavailable('unexpected_recovery_source_changed')
        if expected_attempt < len(paths)-1:
            accepted=c.read(c.regular(paths[expected_attempt+1]/'native-intent.json'))
            if (accepted.get('continuation_kind')!='reentry'
                    or accepted.get('interruption') != dict(path=str(source/'interruption.json'))
                    or accepted.get('recovery_new_context',False) is not bool(new_context)):
                raise ResumeUnavailable('unexpected_recovery_source_changed')
            return accepted
    state = runtime.node_state(root, step)
    original_outcome=(c.native_outcome(prior)
        if (prior/'native-outcome.json').exists() or (prior/'native-outcome.json').is_symlink() else None)
    from . import native_recovery
    completed=bool(original_outcome and original_outcome.get('returncode')==0
        and original_outcome.get('terminal_observed') is True and not original_outcome.get('stop_reason')
        and original_outcome.get('cleanup')=='observed_group_cleaned'
        and not native_recovery.completed_report_missing(original_outcome))
    if state in {'running','sealed','waiting','unstarted'} or state=='terminal' and (not explicit or completed):
        return c.read(c.regular(prior / 'native-intent.json'))
    if state != 'interrupted' and not explicit:
        raise ResumeUnavailable('worker_resume_original_not_interrupted')
    from . import accepted_budget,backends,correction
    head=accepted_budget.read(root)
    if (head.current_job is None or head.current_job['step']!=step
            or head.current_job['job_ref'] != dict(path=str(root/'jobs'/f'{step:03d}.json'))):
        raise ResumeUnavailable('unexpected_recovery_current_job_changed')
    stamp=budget.clock_stamp()
    binding=execution.identity(root,step,len(paths)-1)
    original = c.read(c.regular(prior / 'native-intent.json'))
    accepted_source=accepted_budget.native_attempt(root,step,prior,head=head)
    if accepted_source is None or accepted_source['intent']!=original:
        raise ValueError('Interrupted native intent differs from its accepted original')
    _validate_operator_interrupt(original_outcome,prior,step,original)
    from . import native_recovery
    if (original_outcome is not None and original_outcome.get('stop_reason') in native_recovery.PRELAUNCH_REASONS
            and not _prelaunch_reentry_scope(job,original)):
        raise ResumeUnavailable('technical_restart_original_ineligible')
    proof=(_owner_interruption_proof(prior,binding,original_outcome,stamp,
        intent=original,accepted_meter=accepted_source.get('meter')) if original_outcome is not None
        else runtime.probe_interruption(prior,binding,current_boot=stamp['boot_id']))
    if proof['status']!='stopped':
        raise ResumeUnavailable('unexpected_recovery_'+proof['reason'])
    # The new typed proof observes every retained bridge/watchdog identity and
    # its group directly. A missing old bridge outcome remains missing; it is
    # not stronger than this fresh, exact positive stopped-writer observation.
    settings = configuration_updates.for_step(root, step)
    from . import author_closeout, profiles
    if not isinstance(original.get('budget_slice'), dict):
        raise ResumeUnavailable('worker_resume_interrupted_scope_unavailable')
    author_verified = None
    if author_closeout.author_intent(original):
        try:
            author_verified = author_closeout.verify_intent(root, job, original)
        except (OSError, ValueError, KeyError, TypeError):
            raise ResumeUnavailable('worker_resume_interrupted_scope_unavailable') from None
    repair_valid = None
    if original.get('output_repair') is not None or original.get('work_repair') is not None:
        repair_valid = _valid_inherited_repair(root, step, paths, original)
        if not repair_valid:
            raise ResumeUnavailable('worker_resume_interrupted_scope_unavailable')
    boundary, same_scope = _final_boundary_same_scope(root, step, job, original)
    if automatic is not None:
        if boundary and not same_scope:
            raise ResumeUnavailable('automatic_recovery_final_boundary')
    elif boundary and not same_scope:
        raise ResumeUnavailable('worker_resume_interrupted_scope_unavailable')
    if correction.gate(root,step-1) is not None:
        raise ResumeUnavailable('worker_resume_correction_paused')
    role_settings = backends.role_settings(settings, job=job)
    backend=backends.selected(role_settings).for_job(job)
    mode='new_context' if explicit and (new_context or not backend.supports_resume) else 'same_session'
    session_ref=None
    if mode=='same_session':
        try:
            validate_launcher(root,step)
            session_ref=(_automatic_session_from_facts(root,step,original_outcome,
                original=original,policy=role_settings) if original_outcome is not None
                else session(root,step,prior))
        except ResumeUnavailable:
            if not explicit:raise
            # Session metadata is optional transport context. The already
            # accepted exact task and narrow scope continue in a fresh context.
            mode='new_context'
            context_reason=context_reason or 'native_resume_metadata_unavailable'
    repair_projection = _UNSET
    if mode == 'new_context' and (original.get('output_repair') is not None or original.get('work_repair') is not None):
        repair_projection, _ = _acquire_repair_source_projection(root, step, paths, original, settings=settings)
        if repair_projection is None:
            raise ResumeUnavailable('worker_resume_repair_source_unavailable')
    profile_binding = profiles.binding(settings, job)
    profiles.validate_intent(settings, job, original)
    budget.transition(root, 'advance', 'resume_interrupted_original')
    # The transition publishes a newer accepted clock boundary. The marker
    # snapshot must sample after that mutation, never reuse the probe's stamp.
    stamp=budget.clock_stamp()
    if proof['boot_id']!=stamp['boot_id']:
        raise ResumeUnavailable('unexpected_recovery_current_boot_changed')
    marker = prior / 'interruption.json'
    if not marker.exists():
        snapshot = budget.snapshot(root, sample_stamp=stamp)
        meter = c.read(c.regular(prior / 'usage.json')) if (prior / 'usage.json').exists() else None
        retained_meter=None
        if meter is None and accepted_source.get('status')=='closed' and accepted_source.get('meter') is not None:
            retained_meter=accepted_source['meter'];meter=retained_meter
        reported = meter or dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
        if native._usage_event(dict(type='turn.completed', usage=reported)) != reported:
            raise ValueError('Interrupted native usage changed')
        report = dict(role=job['role'], limits=original['budget_slice']['limits'],
            advance_seconds=budget._node_duration(root,job,original,dict(snapshot,**original['budget_slice']['shared_limits'])),
            observed_tokens=original['budget_slice'].get('previous_tokens',0)+reported['input_tokens']+reported['output_tokens'],
            dispatches=len(paths), usage_observed=meter is not None, **reported)
        retained_report=(original_outcome or {}).get('budget_slice')
        if (isinstance(retained_report,dict) and retained_report.get('role')==job['role']
                and retained_report.get('limits')==original['budget_slice']['limits']
                and type(retained_report.get('advance_seconds')) in (int,float)):
            report=dict(retained_report)
        c.write(marker, dict(task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
            intent_ref=c.record_ref(prior / 'native-intent.json'), stamp=stamp,
            advance_seconds=snapshot['advance_seconds'], budget_slice=report,
            source_session=session_ref,
            **(dict(retained_meter=retained_meter,meter_source='accepted_native_terminal')
                if retained_meter is not None else {}),
            stop_proof=proof,processes={name:dict(path=str(prior/name)) for name in proof['processes']}))
    saved = interruption(root, job, prior)
    # Validate the saved prefix against the same persisted attempt meters used
    # for ordinary continuation admission before publishing a new reentry.
    descriptor=dict(continuation_kind='reentry',interruption=dict(path=str(marker)))
    tokens, seconds = budget._attempt_consumption(root,job,paths,reentry_successor=descriptor)
    anchor = dict(original['budget_slice'], boot_id=budget.clock_stamp()['boot_id'],
        advance_seconds=saved['advance_seconds'], previous_tokens=tokens, previous_seconds=seconds)
    if explicit:
        report=saved['budget_slice']
        settled_meter=({key:report[key] for key in ('input_tokens','cached_input_tokens','output_tokens')}
            if report['usage_observed'] else None)
        if accepted_source['status']!='closed':
            accepted_budget.accept_terminal(root,step,prior,meter=settled_meter,unknown=True)
            accepted_source=dict(accepted_source,status='closed')
        anchor=budget.accept_continuation(root,job,paths,interruption_ref=dict(path=str(marker)),inventory=inventory)
        if 'rework_entry_seconds' in original['budget_slice']:
            anchor['rework_entry_seconds']=original['budget_slice']['rework_entry_seconds']
    number = len(paths); record = execution.origin(root, step) / 'continuations' / f'{number:03d}'
    stopped = None if author_closeout.author_intent(original) else (stopped_checkpoint(prior) if mode == 'new_context' else None)
    record.mkdir(parents=True, exist_ok=True)
    intent = dict(step=step, attempt=number, continuation_kind='reentry',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profile_binding,
        task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
        root_intent_ref=c.record_ref(paths[0] / 'native-intent.json'), previous=execution.proof(prior),
        context_mode=mode,budget_slice=anchor,interruption=c.record_ref(marker),
        **(dict(explicit_recovery=True,recovery_new_context=bool(new_context)) if explicit else {}))
    _propagate_narrow_scope(original, intent, last_record=prior, new_record=record, inherit_repairs=True,
        source_outcome=original_outcome)
    if repair_projection is not _UNSET and repair_projection is not None:
        intent['repair_source_projection'] = repair_projection
    if session_ref is not None:intent['session']=session_ref
    else:
        intent.update(**execution.fresh_context_home(root, step, number,
                policy=role_settings.get('resume_policy') or {}),
            context_reason=context_reason or ('operator_selected_new_context' if new_context else 'native_resume_unsupported_backend'),
            science_resume=new_context_brief(stopped))
    if automatic is not None:
        intent['automatic_recovery']=automatic
    validate_reentry_from_facts(root,job,intent,prior,saved=saved,original=original,settings=role_settings,
        source_session=session_ref,accepted_anchor=anchor,saved_checkpoint=stopped,
        final_boundary=(boundary, same_scope),author_verified=author_verified,
        prior_paths=paths,repair_valid=repair_valid,repair_projection=repair_projection,
        source_outcome=original_outcome)
    from . import accepted_budget
    # A reboot ends this local writer without producing a native outcome.
    # Close its accepted accounting with the retained observed lower bound;
    # the existing operator writer keeps this settlement and the replacement
    # acceptance in one recovery operation, and both ledger writes can resume.
    report = saved['budget_slice']
    meter = ({key: report[key] for key in ('input_tokens', 'cached_input_tokens', 'output_tokens')}
        if report['usage_observed'] else None)
    if accepted_source['status']!='closed':
        accepted_budget.accept_terminal(root,step,prior,meter=meter,unknown=True)
    accepted_budget.accept_native(root,step,record,intent)
    if explicit and automatic is None:(root/'pause.request').unlink(missing_ok=True)
    runtime.start(root, step, number)
    return intent



def _work_exit(root,job,record,reason,*,inventory):
    from . import managed_wait, worker_delivery
    if inventory.stage_end is not None:
        managed_wait.check_ended_admission(root,inventory)
        raise ResumeUnavailable(reason)
    paths=execution.records(root,job['step'])
    _eligible_original(root,job['step'],paths,successful=True,wait_runner=True,
        budgeted=budget.node_limits(root,job) is not None)
    proof=worker_delivery.authorize_exit(root,job,record,reason)
    checkpoint.end_stage(root,job,record,reason,inventory=inventory,work_exit=proof)
    return c.seal_result_from_inventory(root,job['step'],inventory=inventory)


def finish_automatic_work(root, step, decision, reason, *, inventory):
    """Retain the exact completed contribution at a verified host boundary."""
    with budget._operator_writer(root):
        current=automatic_decision(root,step,inventory=inventory)
        if (current!=decision or current.get('work_repair') is None
                or current['action'] not in {'continue','stop'}):
            raise ResumeUnavailable('automatic_recovery_decision_stale')
        if reason not in {'worker_resume_node_exhausted','worker_resume_budget_unavailable',
                'automatic_recovery_continue_limit','automatic_recovery_attempt_limit','wall_limit','token_limit','step_limit'}:
            raise ValueError('Automatic work exit requires a verified original host budget or continue cap')
        if reason in {'automatic_recovery_continue_limit','automatic_recovery_attempt_limit'} and current['reason']!=reason:
            raise ValueError('Automatic work exit has no exhausted original continue cap')
        job=validate_task(root,step,inventory=inventory)
        return _work_exit(Path(root),job,execution.record(root,step),reason,inventory=inventory)


def seal_or_repair(root, step, *, inventory):
    """Try the original seal first; only a frozen opt-in can accept a repair turn."""
    if inventory is None:return c.seal_result(root,step)
    from .protocol import require_current_job
    c._inventory_identity(root,step,inventory)
    if inventory.base is None or inventory.policy is None:
        raise ValueError('Current inventory requires its produced base and policy')
    require_current_job(root,base=inventory.base,job=inventory.job,
        retained=inventory.job,policy=inventory.policy)
    if (execution.origin(root,step)/'result-identity.json').exists():
        return c.seal_result(root,step)
    try:
        job=inventory.job
        record=inventory.record
        if not inventory.science_available:return c.seal_result_from_inventory(root,step,inventory=inventory)
        if not (execution.origin(root,step)/'result-identity.json').exists():
            from . import managed_wait
            managed_wait.before_seal(root,job,record,inventory=inventory)
        if checkpoint.enabled_for_policy(job,settings=inventory.policy) and not (execution.origin(root, step) / 'result-identity.json').exists():
            if inventory.stage_end is not None:
                return c.seal_result_from_inventory(root, step,inventory=inventory)
            saved = checkpoint.validate(root, job, record,inventory=inventory)
            outcome=inventory.native_outcome
            if (outcome.get('returncode') == 0 and not outcome.get('stop_reason')
                    and (not outcome['usage']['unknown_steps'] or budget.native_completion_known(outcome, inventory.policy, job=job))):
                if saved['science']['status'] != 'present':
                    # The seal consumer provides the bound output diagnosis/repair.
                    return c.seal_result_from_inventory(root, step,inventory=inventory)
                science=inventory.payload
                if science is None:
                    if inventory.science_error is not None:raise inventory.science_error
                    if inventory.output_error is not None:raise inventory.output_error
                    raise ValueError('Current inventory requires its produced scientific payload')
                review = fragment_review(root, job)
                review_required = review['requested'] and review['enforced']
                from . import worker_delivery
                delivery=worker_delivery.assessment(root,job,science,record,inventory=inventory)
                if science['stage_intent']!='continue':worker_delivery.require_output_clarification(science,delivery)
                # An unresolved managed result is a retained scientific limit,
                # not ownership of this stopped native writer. The checkpoint
                # and sealed execution facts carry its exact original call to
                # every successor; handing off never authorizes resubmission.
                if science['stage_intent'] in {'handoff','revise_h','review','extract'}:
                    # Explicit ordinary W handoffs retain incomplete work; the
                    # original stopped-writer and managed-wait gates above still apply.
                    checkpoint.end_stage(root,job,record,'worker_'+science['stage_intent'],inventory=inventory)
                    return c.seal_result_from_inventory(root,step,inventory=inventory)
                if review_required and science['stage_intent']=='continue':
                    if delivery['status']=='incomplete':return _work_exit(root,job,record,review['reason'],inventory=inventory)
                    checkpoint.end_stage(root,job,record,review['reason'],inventory=inventory)
                    return c.seal_result_from_inventory(root,step,inventory=inventory)
                if delivery['status']=='partial':
                    checkpoint.end_stage(root,job,record,delivery['reason'],inventory=inventory)
                    return c.seal_result_from_inventory(root,step,inventory=inventory)
                if delivery['status']=='incomplete' and review_required:
                    return _work_exit(root,job,record,review['reason'],inventory=inventory)
                if science['stage_intent']!='continue':worker_delivery.require_delivery(root,job,science,record,inventory=inventory)
                if checkpoint.disposition(science, review_requested=review_required) == 'continue':
                    try:
                        fragment_start(root, step,inventory=inventory)
                    except budget.NodeBudgetUnavailable as error:
                        # A valid scientific contribution is retained at the
                        # original budget boundary, without another native turn.
                        if delivery['status']=='incomplete':return _work_exit(root,job,record,error.reason,inventory=inventory)
                        checkpoint.end_stage(root, job, record, error.reason,inventory=inventory)
                        return c.seal_result_from_inventory(root, step,inventory=inventory)
                    except ResumeUnavailable as error:
                        reason = str(error)
                        if reason == 'worker_fragment_review_requested':
                            reason = error.review_reason
                        elif reason not in {'worker_resume_paused_or_closeout', 'worker_resume_correction_paused'}:
                            raise
                        if delivery['status']=='incomplete':return _work_exit(root,job,record,reason,inventory=inventory)
                        checkpoint.end_stage(root, job, record, reason,inventory=inventory)
                        return c.seal_result_from_inventory(root, step,inventory=inventory)
                    return dict(fragment_continuation=True)
                checkpoint.end_stage(root, job, record, review['reason'] if review_required else 'worker_requested',inventory=inventory)
        return c.seal_result_from_inventory(root, step,inventory=inventory)
    except WorkRepairRequired as error:
        inventory=error.inventory
        from . import managed_wait
        managed_wait.check_ended_admission(root,inventory)
        job=inventory.job;record=inventory.record
        decision=automatic_decision(root,step,inventory=inventory)
        if decision['action'] in {'continue','retry'}:raise AutomaticRecoveryRequired(decision,inventory=inventory)
        if decision['reason'] in {'automatic_recovery_continue_limit','automatic_recovery_attempt_limit'} and decision.get('work_repair') is not None:
            return _work_exit(root,job,record,decision['reason'],inventory=inventory)
        try:return start(root,step,inventory=inventory)
        except budget.NodeBudgetUnavailable as error:return _work_exit(root,job,record,error.reason,inventory=inventory)
        except ResumeUnavailable as error:
            return _work_exit(root,job,record,str(error),inventory=inventory)
    except OutputRepairRequired:
        from . import backends as _repair_backends, managed_wait
        managed_wait.check_ended_admission(root,inventory)
        role_policy = _repair_backends.role_settings(inventory.policy, job=inventory.job)
        if not (role_policy.get('resume_policy') or {}).get('output_repair', False):
            raise
        try:return start(root, step,inventory=inventory)
        except ResumeUnavailable as error:
            error.status='output_repair_unavailable'
            raise


def output_request(root, step, record, *, inventory, source_attempt=None, verify_task=True, author_closeout=False):
    """Recompute a repair binding from verified original final-response bytes."""
    if verify_task:
        job = validate_task(root, step,inventory=inventory)
        if inventory is None:
            from . import handoff_state
            job = handoff_state.material_inputs(root,job,sources={})
    else:
        job = inventory.job if inventory is not None else c.read_job(root / 'jobs' / f'{step:03d}.json')
    if source_attempt is None:source_attempt = len(execution.records(root, step)) - 1
    outcome = c.native_outcome(record)
    if (type(outcome.get('returncode')) is not int or outcome['returncode'] != 0
            or outcome.get('stop_reason')
            or outcome['usage']['unknown_steps'] and not budget.native_completion_known(outcome, _step_settings(root, step, job=job), job=job)):
        raise ValueError('Output repair requires a known completed original turn')
    raw = record / 'science-output.json'
    if outcome.get('output_status') == 'missing':
        if raw.exists() or raw.is_symlink() or (record / 'result.pending.json').exists() or (record / 'result.pending.json').is_symlink():
            raise ValueError('Missing final output identity changed')
        error = OutputRepairRequired('missing_output', 'Return complete scientific JSON; preserve original facts/plans/limits. No work this repair turn; reuse prior results/checkpoints only if they exist.')
    else:
        if c.file_ref(c.regular(raw, limit=None)) != outcome.get('raw_ref'):
            raise ValueError('Original final output changed before repair')
        if inventory is not None and inventory.record==record and inventory.output_error is not None:
            error=inventory.output_error
            return dict(**error.request(),source_attempt=source_attempt,
                outcome_ref=c.record_ref(record/'native-outcome.json'),raw_ref=outcome.get('raw_ref'))
        try:
            if inventory is not None and inventory.record==record:
                science=inventory.payload
            else:
                options=c.response_options(job,author_closeout=author_closeout)
                science=c.science_payload(raw,job['role'],job.get('handoff_protocol',1),'selection' in job,**options)
                science=c._admitted_candidate_payload(root,job,science,inventory=inventory)
            from . import formal_review
            formal_review.validate_choice(root,job,science,inventory=inventory)
            from . import semantic
            semantic.author_choices(root,job,science,inventory=inventory)
            from . import decision
            decision.require_request(job,science)
            if job['role']=='W':
                from . import worker_delivery, candidate_nominations
                worker_delivery.require_delivery(root,job,science,record,inventory=inventory,source_attempt=source_attempt)
                candidate_nominations.require(root,job,science,inventory=inventory)
            if inventory is not None:inventory.materials
        except OutputRepairRequired as failure:
            error = failure
        else:
            raise ValueError('A valid final response does not authorize an output repair')
    return dict(**error.request(), source_attempt=source_attempt,
                outcome_ref=c.record_ref(record / 'native-outcome.json'), raw_ref=outcome.get('raw_ref'),
                **(dict(work_evidence_ref=c.record_ref(record/'work-evidence.json')) if isinstance(error,WorkRepairRequired) else {}))


def _accepted_repair_request(root, step, intent, prior, *, accepted_record=None):
    """Validate a saved repair's exact source, without rejudging old diagnostics."""
    attempt = intent.get('attempt')
    if type(attempt) is not int or attempt < 1:
        raise ValueError('Repair lost its original attempt')
    record_dir = Path(accepted_record) if accepted_record is not None else execution.origin(root, step) / 'continuations' / f'{attempt:03d}'
    accepted = record_dir / 'native-intent.json'
    if not accepted.exists():
        return None  # Admission still uses today's gates.
    request = intent.get('work_repair') or intent.get('output_repair')
    kind = intent.get('continuation_kind', 'repair')
    source_attempt = request.get('source_attempt') if isinstance(request, dict) else None
    valid_source = (
        type(source_attempt) is int
        and (
            (kind == 'repair' and source_attempt == attempt - 1)
            or (
                kind in {'automatic_recovery', 'reentry'}
                and 0 <= source_attempt < attempt
                and (intent.get('output_repair') is None or source_attempt < attempt - 1)
            )
        )
    )
    outcome = c.native_outcome(prior)
    job = c.read(c.regular(Path(root) / 'jobs' / f'{step:03d}.json'))
    if (c.read(c.regular(accepted)) != intent or not isinstance(request, dict)
            or not valid_source
            or not isinstance(request.get('code'), str) or not request['code']
            or not isinstance(request.get('diagnostic'), str)
            or request.get('outcome_ref') != c.record_ref(prior / 'native-outcome.json')
            or request.get('raw_ref') != outcome.get('raw_ref')
            or type(outcome.get('returncode')) is not int or outcome['returncode'] != 0
            or outcome.get('stop_reason')
            or outcome['usage']['unknown_steps'] and not budget.native_completion_known(outcome, _step_settings(root, step, job=job), job=job)):
        raise ValueError('Accepted repair changed its exact completed source')
    raw = prior / 'science-output.json'
    raw_present=raw.exists() or raw.is_symlink()
    if outcome.get('output_status') == 'missing':
        if (outcome.get('raw_ref') is not None or raw_present
                or (prior / 'result.pending.json').exists() or (prior / 'result.pending.json').is_symlink()):
            raise ValueError('Accepted missing output source changed')
    elif raw_present and c.file_ref(c.regular(raw, limit=None)) != outcome.get('raw_ref'):
        raise ValueError('Accepted repair raw original changed')
    # The accepted request retains its source identity even if draft bytes
    # became unavailable. Recovery reports that missing evidence to the agent.
    if intent.get('work_repair') is not None:
        if (job['role'] != 'W' or job.get('formal_review') or job.get('final_only') or job.get('purpose') == 'closeout'
                or outcome.get('output_status') == 'missing' or request.get('code') != 'worker_delivery_incomplete'
                or request.get('work_evidence_ref') != c.record_ref(prior / 'work-evidence.json')
                or raw_present and c.read_scientific_output(raw).get('stage_intent') == 'continue'):
            raise ValueError('Accepted work repair changed its original scope')
    elif request.get('work_evidence_ref') is not None:
        raise ValueError('Output repair cannot acquire scientific work scope')
    return request


def validate_repair(root, step, intent, *, prior_record=None, prior_intents=None, verify_task=True, inventory=None,
        accepted_intent=None, check_current_session=True):
    from . import author_closeout
    request = intent.get('work_repair') or intent.get('output_repair')
    if request is None:
        return
    kind = intent.get('continuation_kind', 'repair')
    attempt = intent.get('attempt')
    if type(attempt) is not int or attempt < 1:
        raise ValueError('Repair lost its original attempt')
    settings = _step_settings(root, step)
    policy = settings.get('resume_policy') or {}
    automatic_work = (
        kind == 'automatic_recovery'
        and intent.get('work_repair') is not None
        and isinstance(request, dict)
        and request.get('source_attempt') == attempt - 1
    )
    if automatic_work:
        validate_automatic(root, step, intent, prior_record=prior_record, prior_intents=prior_intents,
            inventory=inventory,accepted_intent=accepted_intent,check_current_session=check_current_session)
        return
    if kind in {'automatic_recovery', 'reentry'}:
        if intent.get('work_repair') is None and not policy.get('output_repair', False):
            raise ValueError('Output repair is not authorized by the frozen policy')
        first = execution.origin(root, step)
        chain = ([first] if attempt == 1 and prior_record == first else
            [first, *(first / 'continuations' / f'{i:03d}' for i in range(1, attempt))])
        if len(chain) != attempt or (prior_record is not None and chain[-1] != prior_record):
            chain = execution.records(root, step)[:attempt]
        prior_intent = prior_intents[-1] if prior_intents else c.read(c.regular(chain[-1] / 'native-intent.json'))
        if not _valid_inherited_repair(root, step, chain, prior_intent):
            raise ValueError('Accepted inherited repair changed its exact original source')
        source_attempt = request.get('source_attempt') if isinstance(request, dict) else None
        if type(source_attempt) is not int or not 0 <= source_attempt < attempt - 1:
            raise ValueError('Accepted inherited repair changed its exact original source')
        expected = _accepted_repair_request(root, step, intent, chain[source_attempt])
        if expected is not None and request != expected:
            raise ValueError('Accepted output repair differs from its original response failure')
        if intent.get('context_mode') == 'new_context' and (kind == 'reentry' or 'repair_source_projection' in intent):
            projection = (_missing_repair_source_projection(source_attempt)[0]
                if (intent.get('repair_source_projection') or {}).get('status')=='source_unavailable'
                else _repair_source_projection_spec(root, step, chain, prior_intent, settings=settings))
            if projection is None or intent.get('repair_source_projection') != projection:
                raise ValueError('New-context repair reentry changed its exact public source projection')
        return
    if policy.get('output_only') and intent.get('work_repair') is not None:
        raise ValueError('Output-only policy does not authorize scientific work repair')
    if intent.get('work_repair') is None and not validate_launcher(root, step).get('output_repair', False):
        raise ValueError('Output repair is not authorized by the frozen policy')
    prior = prior_record if prior_record is not None else execution.records(root, step)[attempt - 1]
    prior_intent = prior_intents[-1] if prior_intents else c.read(c.regular(prior / 'native-intent.json'))
    if author_closeout.author_intent(prior_intent):
        if intent.get('work_repair') is not None:
            raise ValueError('Repair cannot widen author closeout into scientific work')
        if not author_closeout.author_intent(intent):
            raise ValueError('Repair lost its exact author closeout scope')
        job = c.read(c.regular(Path(root) / 'jobs' / f'{step:03d}.json'))
        author_closeout.validate_intent(root, job, intent)
        for key in _AUTHOR_SCOPE_FIELDS:
            if intent.get(key) != prior_intent.get(key):
                raise ValueError('Repair changed its exact author closeout scope')
        expected_scope = prior_intent.get('scope_source_ref') or c.record_ref(prior / 'native-intent.json')
        if intent.get('scope_source_ref') != expected_scope:
            raise ValueError('Repair changed its exact narrow scope source')
    elif author_closeout.author_intent(intent):
        raise ValueError('Repair cannot acquire author closeout scope')
    expected = _accepted_repair_request(root, step, intent, prior)
    if expected is None:
        expected = output_request(root, step, prior, inventory=inventory, source_attempt=attempt - 1,
            verify_task=verify_task,author_closeout=author_closeout.author_intent(prior_intent))
    if request != expected:
        raise ValueError('Accepted output repair differs from its original response failure')
    if intent.get('context_mode') == 'new_context':
        if (intent.get('session') is not None or not execution.fresh_context_home_matches(
                root, step, intent, policy=policy)):
            raise ValueError('Fresh repair changed its exact native context')
        _validate_new_context_brief(intent, None if author_closeout.author_intent(prior_intent)
            else stopped_checkpoint(prior))
        chain = [execution.origin(root, step), *(execution.origin(root, step) / 'continuations' / f'{i:03d}'
            for i in range(1, attempt))]
        projection = (_missing_repair_source_projection(request['source_attempt'])[0]
            if (intent.get('repair_source_projection') or {}).get('status') == 'source_unavailable'
            else _repair_source_projection_spec(root, step, chain, intent, settings=settings))
        if projection is None or intent.get('repair_source_projection') != projection:
            raise ValueError('Fresh repair changed its exact public source projection')
    elif 'repair_source_projection' in intent:
        raise ValueError('Same-session repair cannot bind a repair source projection')


def validate_repair_chain(root, step, chain):
    """Terminal execution checks every repair source without replaying projections."""
    policy=_step_settings(root, step).get('resume_policy') or {}
    for number, record in enumerate(chain[1:], 1):
        intent = c.read(c.regular(record / 'native-intent.json'))
        if intent.get('continuation_kind') == 'operator_resume':
            prior=chain[number-1]
            accepted_intent=None
            if intent.get('context_mode')=='new_context' and 'science_resume' not in intent:
                from . import accepted_budget
                accepted=accepted_budget.native_attempt(root,step,record)
                if accepted is None:raise ValueError('Operator continuation has no accepted budget original')
                accepted_intent=accepted['intent']
            validate_operator_resume(root,step,intent,prior,
                source=c.read(c.regular(prior/'native-intent.json')),
                outcome=c.read(c.regular(prior/'native-outcome.json')),
                interrupt=c.read(c.regular(prior/'interrupt.request')),
                saved_checkpoint=(stopped_checkpoint(prior)
                    if intent.get('context_mode')=='new_context' else None),
                accepted_intent=accepted_intent,policy=policy)
        if intent.get('output_repair') is not None or intent.get('work_repair') is not None:
            # execution.records already verified task/attempt/previous identities.
            # Avoid terminal -> scientific projection -> terminal recursion.
            historical={}
            if (intent.get('continuation_kind')=='automatic_recovery'
                    and intent.get('work_repair') is not None):
                from . import accepted_budget
                accepted=accepted_budget.native_attempt(root,step,record)
                if accepted is None:raise ValueError('Automatic recovery has no accepted budget original')
                historical=dict(accepted_intent=accepted['intent'],check_current_session=False)
            validate_repair(root, step, intent, prior_record=chain[number - 1],
                prior_intents=[c.read(c.regular(path / 'native-intent.json')) for path in chain[:number]],
                verify_task=False,**historical)


def validate_fragment_chain(root, step, chain):
    from . import author_closeout
    job = c.read(c.regular(root / 'jobs' / f'{step:03d}.json'))
    for number, record in enumerate(chain[1:], 1):
        intent = c.read(c.regular(record / 'native-intent.json'))
        if intent.get('continuation_kind') != 'fragment':
            continue
        settings = _step_settings(root, step, job=job)
        if not checkpoint.enabled_for_policy(job, settings=settings):
            raise ValueError('Fragment continuation requires the original ordinary W task')
        prior = chain[number - 1]
        if author_closeout.author_intent(c.read(c.regular(prior / 'native-intent.json'))):
            raise ValueError('Fragment continuation cannot expand an author closeout scope')
        saved = c.read(c.regular(prior/'checkpoint.json'))
        original = c.native_outcome(prior)
        brief = checkpoint.resume(checkpoint=saved)
        if (intent.get('science_resume') != brief or saved['science']['status'] != 'present'
                or original.get('returncode') != 0 or original.get('stop_reason')
                or original['usage']['unknown_steps'] and not budget.native_completion_known(original, _step_settings(root, step), job=job)):
            raise ValueError('Fragment continuation has no qualified original continuing turn')
        mode = intent.get('context_mode')
        if mode != checkpoint.policy(settings['worker_fragment_policy'])['context']:
            raise ValueError('Fragment context mode changed its frozen policy')
        if mode == 'new_context' and not execution.fresh_context_home_matches(root, step, intent,
                policy=settings.get('resume_policy') or {}):
            raise ValueError('Fresh native context changed its exact attempt namespace')


def fragment_review(root, job):
    """Observe host investment even when the Worker did not call an adapter."""
    from . import experiments
    admission = budget.review_configuration(root, job)
    from .protocol import stage_scope
    scope=stage_scope(root,job)
    native_attempt = dict(number=len(execution.records(root, job['step'])) - 1,
                          execution_key=execution.identity(root, job['step']))
    return experiments.review_status(dict(admission=admission, scope=scope, native_attempt=native_attempt))


def _eligible_original(root, step, paths, *, successful=False, wait_runner=False, budgeted=True):
    """No accepted replacement until the exact old native writer is terminal."""
    last = paths[-1]
    outcome = c.native_outcome(last)
    if (type(outcome.get('returncode')) is not int or outcome['returncode'] == 0 and not successful
            or outcome.get('stop_reason') or outcome.get('cleanup') != 'observed_group_cleaned'):
        raise ResumeUnavailable('worker_resume_terminal_ineligible')
    meter = c.read(c.regular(last / 'usage.json')) if (last/'usage.json').exists() else None
    if meter is not None and native._usage_event(dict(type='turn.completed', usage=meter)) != meter:
        raise ResumeUnavailable('worker_resume_usage_unknown')
    if meter is None and not budget.native_completion_known(outcome, _step_settings(root, step)):
        raise ResumeUnavailable('worker_resume_terminal_ineligible')
    binding = execution.identity(root, step, len(paths) - 1)
    for name in ('runner-process.json', 'native-process.json'):
        if c.record_ref(c.regular(last / name)) != outcome.get('execution_processes', {}).get(name):
            raise ValueError('Original execution process receipt changed')
        identity = c.read(c.regular(last / name))
        if (identity.get('task_ref') != binding or not isinstance(identity.get('boot_id'), str) or not identity['boot_id']
                or any(type(identity.get(key)) is not int or identity[key] <= 0
                       for key in ('pid', 'start_ticks', 'pgid', 'sid', 'ppid'))):
            raise ValueError('Original execution process identity is invalid')
        if name == 'runner-process.json' and wait_runner:
            until = time.monotonic() + 5
            while runtime.process_matches(identity, binding) and time.monotonic() < until:
                time.sleep(.05)
        if runtime.process_matches(identity, binding):
            raise ResumeUnavailable('worker_resume_original_running')
    if budgeted and not isinstance(outcome.get('budget_slice'), dict):
        raise ResumeUnavailable('worker_resume_usage_unknown')
    return outcome


def fragment_start(root, step, *, inventory):
    """Accept the next successful W fragment, never a failure retry or new job."""
    from .protocol import require_current_job
    root = Path(root)
    # Full ordinary fragments are authorized independently from output-only
    # repairs. A completed repair may restore a continuing W response, but the
    # repair turn itself retains its existing no-new-execution boundary.
    head=c._current_inventory_head(root,step,inventory)
    job,settings=inventory.job,inventory.policy
    retained=c.read_accepted_job(root,step,head=head)
    require_current_job(root,base=inventory.base,job=job,retained=retained,policy=settings)
    _task_view(root,step,None,job)
    role_settings=_step_settings(root,step,policy=settings,job=job)
    _launcher_limits(role_settings)
    if not checkpoint.enabled_for_policy(job,settings=settings):
        raise ResumeUnavailable('worker_fragments_unavailable')
    if (execution.origin(root, step) / 'result-identity.json').exists():
        raise ResumeUnavailable('worker_fragment_stage_already_sealed')
    if (root / 'pause.request').exists() or budget.closeout_state(root)['begin'] is not None:
        raise ResumeUnavailable('worker_resume_paused_or_closeout')
    from . import correction
    if correction.gate(root, step - 1) is not None:
        raise ResumeUnavailable('worker_resume_correction_paused')
    from . import fork_runtime
    for later in (number for number in fork_runtime.local_steps(root, include_native=True) if number > step):
        if (execution.origin(root, later) / 'native-intent.json').exists():
            raise ResumeUnavailable('worker_resume_successor_present')
    from . import author_closeout
    paths = inventory.chain
    last = paths[-1]
    if author_closeout.author_intent(inventory.native_intent):
        raise ResumeUnavailable('worker_fragment_special_scope_unavailable')
    saved = checkpoint.validate(root, job, last,inventory=inventory)
    science = inventory.payload
    if saved['science']['status'] != 'present' or checkpoint.disposition(science) != 'continue':
        raise ResumeUnavailable('worker_fragment_not_continuing')
    _eligible_original(root, step, paths, successful=True, wait_runner=True)
    review = fragment_review(root, job)
    if review['requested'] and review['enforced']:
        error = ResumeUnavailable('worker_fragment_review_requested')
        error.review_reason = review['reason']
        raise error
    mode = checkpoint.policy(settings['worker_fragment_policy'])['context']
    maximum = settings['worker_fragment_policy'].get('max_context_windows')
    windows = (inventory.native_outcome.get('metering') or {}).get('context_windows') or {}
    context_version=settings['worker_fragment_policy'].get('context_handoff_version')
    from . import budget_notice
    context_reason=(budget_notice.worker_context_status(maximum,inventory.native_outcome.get('metering'),
        version=context_version)['reason'] if context_version==2 and maximum is not None else None)
    legacy_exhausted=(context_version in (None,1) and mode=='new_context' and maximum is not None
        and type(windows.get('windows_started')) is int and windows['windows_started']>=maximum)
    if context_reason is not None or legacy_exhausted:
        error = ResumeUnavailable('worker_fragment_review_requested')
        error.review_reason = context_reason or 'worker_context_review_due'
        raise error
    session_ref = session(root, step, last) if mode == 'same_session' else None
    from . import profiles
    profile_binding = profiles.binding(settings, job)
    profiles.validate_intent(settings, job, inventory.intents[0])
    # All previous targets and shared authorization are cumulatively consumed.
    budget.transition(root, 'advance', 'accepted_worker_fragment')
    anchor = budget.accept_continuation(root, job, paths,inventory=inventory)
    number = len(paths)
    record = execution.origin(root, step) / 'continuations' / f'{number:03d}'
    record.mkdir(parents=True, exist_ok=True)
    intent = dict(step=step, attempt=number, continuation_kind='fragment', context_mode=mode,
                  operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION, **profile_binding,
                  task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
                  root_intent_ref=c.record_ref(paths[0] / 'native-intent.json'), previous=execution.proof(last),
                  fragment_checkpoint=dict(path=(last / 'checkpoint.json').relative_to(root).as_posix()),
                  science_resume=checkpoint.resume(checkpoint=saved), budget_slice=anchor)
    if session_ref is not None:
        intent['session'] = session_ref
    else:
        intent.update(execution.fresh_context_home(root, step, number,
            policy=role_settings.get('resume_policy') or {}))
    from . import accepted_budget
    accepted_budget.accept_native(root,step,record,intent)
    runtime.start(root, step, number)
    return intent


def operator_resume_binding(record, attempt):
    return dict(source_attempt=attempt, intent_ref=dict(path=str(record/'native-intent.json')),
        outcome_ref=dict(path=str(record/'native-outcome.json')),
        interrupt_ref=dict(path=str(record/'interrupt.request')))


def operator_resume_source(record, intent, outcome, request):
    """Pure exact-source predicate, also consumed by the budget owner."""
    from . import native_recovery
    attempt = intent.get('attempt', 0)
    return (type(attempt) is int and attempt >= 0
        and request == operator_resume_binding(record, attempt)
        and type(intent.get('operator_interrupt_version')) is int
        and intent['operator_interrupt_version'] == native.OPERATOR_INTERRUPT_VERSION
        and (native_recovery.quota_launch_refused(outcome,intent=intent)
            or outcome.get('stop_reason') == 'operator_interrupt'
                and (outcome.get('cleanup') == 'observed_group_cleaned'
                    or outcome.get('native_started') is False and outcome.get('cleanup') is None)))


def validate_operator_resume(root, step, intent, prior, *, source, outcome, interrupt, saved_checkpoint,
        policy, accepted_intent=None):
    """Pure validation of facts acquired once by the operation owner."""
    from . import author_closeout
    _validate_operator_interrupt(outcome,prior,step,source)
    if (intent.get('continuation_kind') != 'operator_resume'
            or not operator_resume_source(prior, source, outcome, intent.get('operator_resume'))
            or intent.get('attempt') != source.get('attempt', 0) + 1
            or intent.get('task_ref') != source.get('task_ref')
            or author_closeout.author_intent(source)
            or source.get('output_repair') or source.get('work_repair')
            or intent.get('context_mode') not in {'same_session','new_context'}
            or intent.get('context_mode') == 'new_context' and (
                intent.get('session') is not None
                or not execution.fresh_context_home_matches(root, step, intent, policy=policy))
            or intent.get('context_mode') == 'same_session' and (
                not isinstance(intent.get('session'),dict) or intent.get('operator_new_context') is not False)
            or interrupt != native.interrupt_binding(
                prior, step, source.get('attempt', 0), source)):
        raise ValueError('Operator continuation changed its exact interrupted original')
    _validate_consultation_handoff(source, intent, outcome, accepted_intent=accepted_intent)
    _validate_new_context_brief(intent, saved_checkpoint, accepted_intent=accepted_intent)


def _start_operator_resume(root, step, *, expected_attempt, native_intent_ref, new_context=False):
    from . import accepted_budget, author_closeout, backends, correction, fork_runtime, profiles, worker_execution_bridge, native_recovery
    if type(expected_attempt) is not int or expected_attempt < 0:
        raise ResumeUnavailable('operator_resume_exact_attempt_required')
    paths = execution.records(root, step)
    source = execution.origin(root, step)
    if expected_attempt:
        source = source/'continuations'/f'{expected_attempt:03d}'
    if native_intent_ref != dict(path=str(source/'native-intent.json')):
        raise ResumeUnavailable('operator_resume_original_reference_changed')
    if expected_attempt < len(paths)-1:
        successor = c.read(c.regular(paths[expected_attempt+1]/'native-intent.json'))
        if (successor.get('continuation_kind') != 'operator_resume'
                or successor.get('operator_resume') != operator_resume_binding(source, expected_attempt)
                or successor.get('operator_new_context') is not bool(new_context)):
            raise ResumeUnavailable('operator_resume_source_attempt_changed')
        return native.wait_native(root, step, _reentry_started=True)
    if expected_attempt != len(paths)-1:
        raise ResumeUnavailable('operator_resume_source_attempt_changed')
    job = validate_task(root, step)
    head = accepted_budget.read(root)
    settings = c.settings_for_job(root, job, base=head.base, head=head)
    intents = [c.read(c.regular(path/'native-intent.json')) for path in paths]
    original = intents[-1]
    outcome = c.read(c.regular(source/'native-outcome.json'))
    _validate_operator_interrupt(outcome,source,step,original)
    request = operator_resume_binding(source, expected_attempt)
    if not operator_resume_source(source, original, outcome, request):
        raise ResumeUnavailable('operator_resume_original_not_cleanly_interrupted')
    if (any(_special_reentry_scope(job,item) for item in intents)
            or head['closeout'] is not None or head['final_return'] is not None):
        raise ResumeUnavailable('operator_resume_special_scope_requires_existing_recovery')
    task = dict(path=str(root/'jobs'/f'{step:03d}.json'))
    if (head.current_job is None or head.current_job['step'] != step
            or head.current_job['job_ref'] != task or original.get('task_ref') != task
            or (execution.origin(root,step)/'result-identity.json').exists()
            or any((execution.origin(root,later)/'native-intent.json').exists()
                for later in fork_runtime.local_steps(root,include_native=True) if later > step)):
        raise ResumeUnavailable('operator_resume_current_job_changed')
    if correction.gate(root,step-1) is not None:
        raise ResumeUnavailable('worker_resume_correction_paused')
    quota_refused=native_recovery.quota_launch_refused(outcome,intent=original)
    interrupt_path=source/'interrupt.request'
    if quota_refused and not interrupt_path.exists():
        # This receipt records this explicit operator request. The native
        # refusal keeps its real quota reason and remains unmodified.
        c.write(interrupt_path,native.interrupt_binding(source,step,expected_attempt,original))
    interrupt=c.read(c.regular(interrupt_path))
    if interrupt != native.interrupt_binding(source,step,expected_attempt,original):
        raise ValueError('Operator continuation lost its exact interrupt request')
    binding = execution.identity(root,step,expected_attempt)
    missing_process_receipts=[]
    for name in ('runner-process.json','native-process.json',*(('watchdog-process.json',) if quota_refused else ())):
        path=source/name
        if not path.exists():
            if quota_refused and name in {'runner-process.json','watchdog-process.json'}:
                raise ResumeUnavailable('operator_resume_quota_stop_process_receipt_missing')
            if outcome.get('native_started') is not False:
                missing_process_receipts.append(name)
            continue  # The exact owner outcome already positively confirms cleanup.
        receipt=c.read(c.regular(path))
        if (not isinstance(receipt,dict) or receipt.get('task_ref') != binding
                or not isinstance(receipt.get('boot_id'),str) or not receipt['boot_id']
                or any(type(receipt.get(key)) is not int or receipt[key] <= 0
                    for key in ('pid','start_ticks','pgid','sid','ppid'))):
            raise ValueError('Operator continuation original process identity changed')
        retained=(outcome.get('execution_processes') or {}).get(name)
        if retained is not None and retained != dict(path=str(path)):
            raise ValueError('Operator continuation original process reference changed')
        if runtime.process_matches(receipt,binding):
            raise ResumeUnavailable('worker_resume_original_running')
    worker_execution_bridge.stopped(source,binding)
    role_settings = backends.role_settings(settings, job=job)
    backend=backends.selected(role_settings).for_job(job)
    mode='new_context' if new_context or not backend.supports_resume else 'same_session'
    session_ref=None
    if mode=='same_session':
        limits=role_settings.get('resume_policy') or {}
        used=sum(item.get('continuation_kind') in {'repair','operator_resume'} and item.get('session') is not None for item in intents)
        if used >= limits.get('max_attempts',0):
            raise ResumeUnavailable('operator_resume_session_limit_select_new_context')
        session_ref=_automatic_session_from_facts(root,step,outcome,original=original,policy=role_settings)
    profiles.validate_intent(settings,job,intents[0])
    meter=c.read(c.regular(source/'usage.json')) if (source/'usage.json').exists() else None
    current=head['current_native']
    if current is not None:
        if current['record'] != source.relative_to(root).as_posix():
            raise ResumeUnavailable('operator_resume_current_attempt_changed')
        accepted_budget.accept_terminal_from_base(root,step,source,base=head.base,meter=meter,
            unknown=(outcome.get('metering') or {}).get('coverage') != 'terminal',metering=outcome.get('metering'))
    budget.transition(root,'advance','explicit_operator_interrupt_continuation')
    anchor=budget.accept_continuation(root,job,paths,operator_resume=request)
    number=len(paths);record=execution.origin(root,step)/'continuations'/f'{number:03d}'
    intent=dict(step=step,attempt=number,continuation_kind='operator_resume',operator_resume=request,
        operator_new_context=bool(new_context),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,context_mode=mode,
        **profiles.binding(settings,job),task_ref=task,root_intent_ref=c.record_ref(paths[0]/'native-intent.json'),
        previous=execution.proof(source),budget_slice=anchor)
    stopped = stopped_checkpoint(source) if mode=='new_context' else None
    if session_ref is not None:
        intent['session']=session_ref
        # The interrupted or refused slot never delivered its first turn: the
        # requester session and its accepted advice handoff stay one binding.
        handoff=_pending_consultation_handoff(original,outcome)
        if handoff is not None:intent['worker_continuation']=copy.deepcopy(handoff)
    else:
        intent.update(execution.fresh_context_home(root, step, number,
            policy=role_settings.get('resume_policy') or {}))
        intent['context_reason']='operator_selected_new_context' if new_context else 'native_resume_unsupported_backend'
        intent['science_resume']=new_context_brief(stopped)
    if missing_process_receipts:
        intent['source_missing_process_receipts']=missing_process_receipts
    validate_operator_resume(root,step,intent,source,source=original,outcome=outcome,
        interrupt=interrupt,saved_checkpoint=stopped,policy=role_settings.get('resume_policy') or {})
    record.mkdir(parents=True,exist_ok=True)
    accepted_budget.accept_native(root,step,record,intent)
    (root/'pause.request').unlink(missing_ok=True)
    runtime.start(root,step,number)
    return native.wait_native(root,step,_reentry_started=True)


def _resume_task(root, step, inventory):
    from . import accepted_budget
    from .protocol import require_current, require_current_job
    root=Path(root)
    base=require_current(root)
    retained=c.read(c.regular(root/'jobs'/f'{step:03d}.json'))
    head=accepted_budget.load(root,base=base)
    policy=c.settings_for_job(root,retained,base=base,head=head)
    require_current_job(root,base=base,job=inventory.job if inventory is not None else retained,
        retained=retained,policy=policy)
    return retained


def start(root, step, *, inventory=None, expected_attempt=None, after_interrupt=False, native_intent_ref=None, new_context=False):
    from . import native_recovery
    root=Path(root)
    retained=_resume_task(root,step,inventory)
    if after_interrupt:
        with budget._operator_writer(root):
            paths=execution.records(root,step)
            if type(expected_attempt) is not int or not 0<=expected_attempt<len(paths):
                raise ResumeUnavailable('unexpected_recovery_exact_attempt_required')
            source=paths[expected_attempt]
            if native_intent_ref != dict(path=str(source/'native-intent.json')):
                raise ResumeUnavailable('unexpected_recovery_source_changed')
            if not (source/'native-outcome.json').exists():
                before=paths[-1]
                reenter(root,step,explicit=True,expected_attempt=expected_attempt,
                    native_intent_ref=native_intent_ref,new_context=new_context)
                return native.wait_native(root,step,_reentry_started=execution.record(root,step)!=before)
            source_outcome=c.native_outcome(source)
            if (source_outcome.get('returncode')==0 and source_outcome.get('terminal_observed') is True
                    and not source_outcome.get('stop_reason') and source_outcome.get('cleanup')=='observed_group_cleaned'
                    and not native_recovery.completed_report_missing(source_outcome)):
                return native.wait_native(root,step)
            if source_outcome.get('stop_reason') not in {'operator_interrupt','provider_quota_exhausted'}:
                before=paths[-1]
                reenter(root,step,explicit=True,expected_attempt=expected_attempt,
                    native_intent_ref=native_intent_ref,new_context=new_context)
                return native.wait_native(root,step,_reentry_started=execution.record(root,step)!=before)
            source_intent=c.read(c.regular(source/'native-intent.json'))
            job=_task_view(root,step,None,retained)
            if _special_reentry_scope(job,source_intent):
                before=paths[-1]
                _reenter_locked(root,step,explicit=True,expected_attempt=expected_attempt,
                    native_intent_ref=native_intent_ref,new_context=new_context,job=job)
                return native.wait_native(root,step,_reentry_started=execution.record(root,step)!=before)
            return _start_operator_resume(root,step,expected_attempt=expected_attempt,
                native_intent_ref=native_intent_ref,new_context=new_context)
    if (execution.origin(root, step) / 'result-identity.json').exists():
        return c.read(execution.origin(root,step)/'result.json')
    paths = execution.records(root, step)
    state=runtime.node_state(root,step)
    if state == 'interrupted':
        reenter(root, step)
        return native.wait_native(root, step, _reentry_started=True)
    ended_wait=(state=='waiting' and inventory is not None and inventory.record==paths[-1]
        and inventory.stage_end is not None)
    if (state in {'running','unstarted'} or state=='waiting' and not ended_wait
            or len(paths)>1 and state=='unknown'):
        return native.wait_native(root, step)  # An accepted attempt is collected before cap checks.
    last = paths[-1]
    outcome = c.native_outcome(last)
    from . import native_recovery
    if native_recovery.never_started(outcome):
        return _start_technical_restart(root,step,paths,outcome=outcome,
            expected_attempt=expected_attempt)
    if expected_attempt is not None:
        if (type(expected_attempt) is not int or expected_attempt < 0
                or expected_attempt >= len(paths)-1
                or (c.read(c.regular(paths[expected_attempt+1]/'native-intent.json')).get('technical_restart') or {}).get('source_attempt') != expected_attempt):
            raise ResumeUnavailable('technical_restart_source_attempt_changed')
        return native.wait_native(root,step)
    if inventory is None:inventory=c.accept_current_inventory(root,step)
    job = inventory.job
    repair = None
    limits = None
    work_repair=False
    if outcome.get('returncode') == 0 and not outcome.get('stop_reason'):
        try:
            if checkpoint.enabled(root, job):
                if outcome.get('output_status') == 'missing':
                    raise OutputRepairRequired('missing_output', 'Return the missing scientific summary without rerunning completed work.')
                if inventory.output_error is not None:
                    raise inventory.output_error
                science=inventory.payload
                from . import worker_delivery, candidate_nominations
                if science['stage_intent']!='continue' or (last/'stage-end.json').exists():
                    worker_delivery.require_delivery(root,job,science,last,inventory=inventory)
                    candidate_nominations.require(root,job,science,inventory=inventory)
                if (last/'stage-end.json').exists():return c.seal_result_from_inventory(root, step,inventory=inventory)
                return native.wait_native(root,step,inventory=inventory)
            return c.seal_result_from_inventory(root, step,inventory=inventory)
        except WorkRepairRequired as error:
            inventory=error.inventory
            repair=output_request(root,step,last,inventory=inventory)
            work_repair=True
        except OutputRepairRequired:
            limits = _launcher_limits(_step_settings(root, step, policy=inventory.policy, job=job))
            if not limits.get('output_repair', False):
                raise
            repair = output_request(root, step, last,inventory=inventory)
    if limits is None:
        limits = _launcher_limits(_step_settings(root, step, policy=inventory.policy, job=inventory.job))
    closeout = budget.closeout_state(root)['begin']
    job = inventory.job
    if limits.get('output_only') and (repair is None or work_repair):
        raise ResumeUnavailable('worker_resume_output_only')
    final_repair = repair is not None and not work_repair and budget.final_a_barrier(root) is not None and budget.final_a_barrier(root)['step']==step
    if (root / 'pause.request').exists() or (closeout is not None and job.get('purpose') != 'closeout' and not final_repair):
        raise ResumeUnavailable('worker_resume_paused_or_closeout')
    from . import correction
    if correction.gate(root, step - 1) is not None:
        raise ResumeUnavailable('worker_resume_correction_paused')
    if list(paths)!=list(inventory.chain):
        raise ValueError('Current inventory belongs to another task or attempt')
    repairs = sum(item.get('continuation_kind', 'repair') == 'repair' for item in inventory.intents[1:])
    if repairs >= limits['max_attempts']:raise ResumeUnavailable('worker_resume_limit')
    settings = inventory.policy
    from . import fork_runtime
    for later in (number for number in fork_runtime.local_steps(root, include_native=True) if number > step):
        if (execution.origin(root, later) / 'native-intent.json').exists():
            raise ResumeUnavailable('worker_resume_successor_present')
    original_intent = inventory.intents[0]
    if original_intent.get('task_ref') != c.record_ref(root / 'jobs' / f'{step:03d}.json'):
        raise ValueError('Original native task identity changed')
    _task_view(root,step,inventory,retained)
    _eligible_original(root, step, paths, successful=repair is not None, wait_runner=repair is not None)
    try:
        session_ref = session(root, step, last)
        context_reason = None
    except ResumeUnavailable as error:
        if repair is None:raise
        session_ref = None
        context_reason = str(error)
    from . import author_closeout, profiles
    last_intent = inventory.native_intent
    if work_repair and author_closeout.author_intent(last_intent):
        raise ValueError('Repair cannot widen author closeout into scientific work')
    profile_binding = profiles.binding(settings, job)
    profiles.validate_intent(settings, job, original_intent)
    number = len(paths)
    budget.transition(root, 'advance', 'explicit_worker_continuation')
    anchor = budget.accept_continuation(root, job, paths, output_repair=repair if not work_repair else None,inventory=inventory)
    record = execution.origin(root, step) / 'continuations' / f'{number:03d}'
    record.mkdir(parents=True, exist_ok=True)
    intent = dict(step=step, attempt=number, continuation_kind='repair',
                  operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
                  **profile_binding, task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
                  root_intent_ref=c.record_ref(paths[0] / 'native-intent.json'), previous=execution.proof(last),
                  budget_slice=anchor,
                  **({('work_repair' if work_repair else 'output_repair'):repair} if repair is not None else {}))
    if session_ref is not None:
        intent['session'] = session_ref
    else:
        intent.update(context_mode='new_context', context_reason=context_reason,
            science_resume=new_context_brief(None if author_closeout.author_intent(last_intent)
                else stopped_checkpoint(last)))
        intent.update(execution.fresh_context_home(root, step, number, policy=limits))
        intent['repair_source_projection'], _ = _acquire_repair_source_projection(
            root, step, paths, intent, settings=settings)
    _propagate_narrow_scope(last_intent, intent, last_record=last, new_record=record,
        set_context_mode='same_session' if session_ref is not None else 'new_context', inherit_repairs=False)
    validate_repair(root,step,intent,prior_record=last,
        prior_intents=inventory.intents,
        verify_task=False,inventory=inventory)
    from . import accepted_budget
    accepted_budget.accept_native(root,step,record,intent)
    runtime.start(root, step, number)
    return native.wait_native(root, step)


def validate_wake(root,step,intent,prior,*,chain=None):
    from . import author_closeout, managed_wait, experiments
    job=c.read(root/'jobs'/f'{step:03d}.json')
    limits=validate_wake_policy(root,step)
    if (job['role']!='W' or job.get('formal_review') or job.get('final_only')
            or job.get('final_report') or job.get('purpose')=='closeout'):
        raise ValueError('Execution wake requires the original ordinary W task')
    request=intent['execution_wake']
    waiting_path=Path(request['waiting']['path'])
    waiting_record=prior
    if intent.get('continuation_kind') in {'automatic_recovery','reentry'}:
        if chain is None:
            attempt=intent.get('attempt')
            first=execution.origin(root,step)
            chain=[first] if attempt==1 and prior==first else [
                first,*(first/'continuations'/f'{i:03d}' for i in range(1,attempt))]
            if len(chain)!=attempt or chain[-1]!=prior:
                chain=execution.records(root,step)[:attempt]
        waiting_record=waiting_path.parent
        if waiting_record not in chain or waiting_path!=waiting_record/managed_wait.NAME:
            raise ValueError('Execution wake changed its original waiting checkpoint')
        wait_idx=chain.index(waiting_record)
        for idx in range(wait_idx+1,len(chain)):
            item_intent=c.read(c.regular(chain[idx]/'native-intent.json'))
            expected_kind='execution_wake' if idx==wait_idx+1 else None
            if (item_intent.get('execution_wake')!=request
                    or (expected_kind is not None and item_intent.get('continuation_kind')!=expected_kind)
                    or (expected_kind is None and item_intent.get('continuation_kind') not in {'automatic_recovery','reentry'})
                    or _completed_outcome(chain[idx])):
                raise ValueError('Execution wake changed its original waiting checkpoint')
    elif waiting_path!=prior/managed_wait.NAME:
        raise ValueError('Execution wake changed its original waiting checkpoint')
    if intent.get('continuation_kind')=='execution_wake' and intent.get('context_mode')=='new_context':
        if (intent.get('session') is not None
                or intent.get('context_reason') not in {'worker_resume_metadata_unavailable','worker_resume_thread_unavailable'}
                or not execution.fresh_context_home_matches(root,step,intent,policy=limits)):
            raise ValueError('Execution wake changed its new-context scope')
        _validate_new_context_brief(intent,stopped_checkpoint(waiting_record))
    source=c.read(c.regular(waiting_record/'native-intent.json'))
    repair=source.get('output_repair') is not None
    if (author_closeout.author_intent(source)
            or repair and (type(source.get('attempt')) is not int or source['attempt']<1
                or not checkpoint.enabled(root,job))):
        raise ValueError('Execution wake cannot expand a special continuation scope')
    value=managed_wait.validate(root,job,waiting_record)
    if repair and c.read(c.regular(waiting_record/'checkpoint.json'))['science']['status']!='present':
        raise ValueError('Execution wake requires a successfully completed ordinary W output repair')
    if request['waiting']!=experiments.proof(waiting_record/managed_wait.NAME):
        raise ValueError('Execution wake changed its original waiting checkpoint')
    expected=[]
    for item in value['calls']:
        path=Path(item['accepted']['path']).parent/'execution-observation.json'
        observed=c.read(c.regular(path))
        accepted=c.read(Path(item['accepted']['path']))
        # Independent ordinary-stage permission may consume an older accepted
        # original after JSON repair; it grants no execution in that repair turn.
        if repair and (type(accepted.get('native_attempt',{}).get('number')) is not int
                or not 0<=accepted['native_attempt']['number']<source['attempt']):
            raise ValueError('Execution wake after output repair requires previously accepted ordinary work')
        _,config=managed_wait._config(root,job,accepted)
        experiments.verify_observation(observed,lambda proof:Path(proof['path']),interface=config['execution_interface'])
        expected.append(experiments.proof(path))
    if request['observations']!=expected:raise ValueError('Execution wake differs from the same original terminal observations')


def _wake_session(root,step,*,outcome,backend):
    """Select an optional session without disguising hard original failures."""
    facts=_outcome_session_facts(outcome)
    retained=facts['session']
    if isinstance(retained,dict) and retained.get('thread_id')!=facts['thread']:
        raise ValueError('Execution wake changed its original native thread')
    if backend.recovery_capability('resume').get('status')!='supported':
        raise ResumeUnavailable('worker_resume_unsupported_backend')
    try:
        return _session_from_facts(root,step,facts,backend=backend,home=None,
            session_path=None,identity_proof=False),None
    except ResumeUnavailable as error:
        from .native_usage import MetadataUnavailable
        # The session helper also wraps identity/path failures. Only expected
        # absent optional metadata may choose a new context; preserve a real
        # binding failure or host I/O error instead of widening its meaning.
        if (str(error) not in {'worker_resume_metadata_unavailable','worker_resume_thread_unavailable'}
                or error.__cause__ is not None and not isinstance(error.__cause__,(MetadataUnavailable,FileNotFoundError))):
            raise
        return None,str(error)


def wake_start(root,step,observations,*,inventory=None):
    """Resume one successful suspended native turn, sharing original finite authorization."""
    from . import managed_wait, experiments
    limits=validate_wake_policy(root, step);job=validate_task(root,step,inventory=inventory);paths=execution.records(root,step);last=paths[-1]
    if inventory is None:
        from . import handoff_state
        job = handoff_state.material_inputs(root,job,sources={})
    if (execution.origin(root,step)/'result-identity.json').exists():raise ResumeUnavailable('execution_wake_stage_already_sealed')
    if (root/'pause.request').exists() or budget.closeout_state(root)['begin'] is not None:
        raise ResumeUnavailable('worker_resume_paused_or_closeout')
    from . import correction
    if correction.gate(root,step-1) is not None:raise ResumeUnavailable('worker_resume_correction_paused')
    from . import fork_runtime
    if any((execution.origin(root,later)/'native-intent.json').exists()
            for later in fork_runtime.local_steps(root, include_native=True) if later > step):
        raise ResumeUnavailable('worker_resume_successor_present')
    request=dict(waiting=experiments.proof(last/managed_wait.NAME),observations=observations)
    # Check ordinary-W scope and each exact terminal original before accepting
    # another dispatch or advancing any cumulative budget anchor.
    validate_wake(root,step,dict(execution_wake=request),last)
    outcome=_eligible_original(root,step,paths,successful=True,wait_runner=True)
    from . import backends, profiles
    settings=configuration_updates.for_step(root,step)
    role_settings=backends.role_settings(settings,job=job)
    session_ref,context_reason=_wake_session(root,step,outcome=outcome,backend=backends.selected(role_settings))
    profile_binding=profiles.binding(settings,job)
    profiles.validate_intent(settings,job,c.read(paths[0]/'native-intent.json'))
    number=len(paths)
    budget.transition(root,'advance','accepted_execution_wake')
    anchor=budget.accept_continuation(root,job,paths)
    record=execution.origin(root,step)/'continuations'/f'{number:03d}'
    record.mkdir(parents=True,exist_ok=True)
    intent=dict(step=step,attempt=number,continuation_kind='execution_wake',
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,**profile_binding,
        task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),root_intent_ref=c.record_ref(paths[0]/'native-intent.json'),
        previous=execution.proof(last),budget_slice=anchor,execution_wake=request)
    if session_ref is not None:intent['session']=session_ref
    else:
        intent.update(context_mode='new_context',context_reason=context_reason,
            science_resume=new_context_brief(stopped_checkpoint(last)))
        intent.update(execution.fresh_context_home(root,step,number,policy=limits))
    from . import accepted_budget
    accepted_budget.accept_native(root,step,record,intent)
    runtime.start(root,step,number)
    return intent
