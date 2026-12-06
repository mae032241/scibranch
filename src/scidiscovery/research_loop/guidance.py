"""Scientific role guidance, frozen as literal text when preparing a task.

The text is written for the model that reads it: it says why the role was
called, what a good result looks like and who reads that result. Statements
about permissions and qualification are made once, in the shared background.
"""
from . import prompts

MAX_BYTES = 12288
WORK_UNITS = {
    name: prompts.load('work_units', name)
    for name in ('screen', 'improve', 'validate', 'repair')
}

# Shared by all four roles so that permissions and qualification are stated once.
BACKGROUND_CONTEXT = prompts.load('shared', 'background_context')
BACKGROUND_SCOPE = prompts.load('shared', 'background_scope')
BACKGROUND = prompts.load('shared', 'background')
WORKER_DELIVERY_OWNER_BACKGROUND = prompts.load('shared', 'worker_delivery_owner_background')

# Request conventions shared by every scientific request. Native rendering puts
# them once in the backend's instruction channel, never in the per-turn text.
REQUEST_CONVENTIONS = prompts.load('shared', 'request_conventions')

WORKER_RESEARCH_GUIDANCE = prompts.load('role_w', 'research_guidance')
WORKER_DELIVERY_CONTROL = prompts.load('role_w', 'delivery_control')
WORKER_DELIVERY_OWNER_HANDOFF = prompts.load('role_w', 'delivery_owner_handoff')

# Current scientific advice is frozen once; per-task subagent/E guidance lives in role_contract.
ADVISORY_WORKER_FIRST = {
    'H': prompts.load('role_h', 'instruction'),
    'W': prompts.load('role_w', 'instruction'),
    'A': prompts.load('role_a', 'instruction'),
    'E': prompts.load('role_e', 'instruction'),
}

DEFAULT = ADVISORY_WORKER_FIRST
# Job readers select the explicitly frozen owner arm; omission retains control wording.
WORKER_DELIVERY_OWNER = dict(
    ADVISORY_WORKER_FIRST,
    W=prompts.load('role_w', 'delivery_owner_instruction'),
)
ADVISORY_WORKER_FIRST_NO_REVIEW = dict(
    ADVISORY_WORKER_FIRST,
    W=prompts.load('role_w', 'instruction_no_review'),
)
WORKER_DELIVERY_OWNER_NO_REVIEW = dict(
    ADVISORY_WORKER_FIRST,
    W=prompts.load('role_w', 'delivery_owner_no_review_instruction'),
)


def is_builtin_worker_instruction(text):
    return isinstance(text, str) and text in (
        ADVISORY_WORKER_FIRST['W'],
        WORKER_DELIVERY_OWNER['W'],
        ADVISORY_WORKER_FIRST_NO_REVIEW['W'],
        WORKER_DELIVERY_OWNER_NO_REVIEW['W'],
    )


def role_instruction(job):
    """Select defaults from an already-frozen arm; callers preserve authored text."""
    owner = job.get('worker_delivery_owner') is True
    no_review = job.get('worker_review_consultation') is False
    if owner:
        selected = WORKER_DELIVERY_OWNER_NO_REVIEW if no_review else WORKER_DELIVERY_OWNER
    else:
        selected = ADVISORY_WORKER_FIRST_NO_REVIEW if no_review else ADVISORY_WORKER_FIRST
    return selected[job['role']]


def advisory_assessment(job):
    """The frozen ordinary-advice contract excludes protected/final scopes."""
    return (
        job.get('role') == 'A'
        and purpose(job) in {'assessment', 'worker_consultation'}
        and not any(job.get(key) for key in ('engineering_repair', 'author_correction', 'correction_request'))
    )


ASSESSMENT_SCOPE = prompts.load('role_a', 'assessment_scope')
ADVISORY_CANDIDATE_AUDIT = prompts.load('role_a', 'advisory_candidate_audit')
DELIVERY_CANDIDATE_COMPARISON = prompts.load('role_a', 'delivery_candidate_comparison')
DELIVERY_JUDGMENT = prompts.load('role_a', 'delivery_judgment')
DELIVERY_HIGH_LEVERAGE_GAPS = prompts.load('role_a', 'delivery_high_leverage_gaps')
DELIVERY_REASSESSMENT_CONVERGENCE = prompts.load('role_a', 'delivery_reassessment_convergence')
DELIVERY_REVIEW_CURRENT_EVIDENCE = prompts.load('role_a', 'delivery_review_current_evidence')

DELIVERY_RETURN_REPAIR_COMMON = prompts.load('role_w', 'delivery_return_repair_common')
DELIVERY_RETURN_REPAIR = prompts.load('role_w', 'delivery_return_repair')
WORKER_DELIVERY_OWNER_RETURN_REPAIR = prompts.load('role_w', 'worker_delivery_owner_return_repair')

EMPTY_DELIVERY_CATALOGUE = prompts.load('role_a', 'empty_delivery_catalogue')


def purpose(job):
    """Interpret existing task flags only; no scheduling or new control state."""
    if job.get('formal_review') or job.get('purpose') == 'formal_review':
        return 'formal_review'
    if job.get('purpose') == 'worker_consultation':
        return 'worker_consultation'
    if job.get('final_only') or job.get('final_report'):
        return 'protected_closeout'
    from . import delivery_review
    review_scope = delivery_review.scope(job)
    if review_scope:
        return review_scope
    if job.get('purpose') == 'closeout':
        return 'closeout'
    return 'assessment' if job['role'] == 'A' else 'research'


_BOUNDED_SUBAGENT_GUARDRAIL = prompts.load('role_w', 'bounded_subagent_guardrail')


def role_contract(job, *, review_phase=None):
    """One current model-facing purpose contract, frozen with each new task."""
    if review_phase not in {None, 'initial', 'reassessment', 'unknown'}:
        raise ValueError(f'Unsupported delivery review phase: {review_phase!r}')
    role, scope = job['role'], purpose(job)
    if (
        role == 'W'
        and scope == 'research'
        and not any(job.get(key) for key in ('engineering_repair', 'author_correction', 'correction_request'))
    ):
        if job.get('native_subagents') is True:
            return prompts.load('role_w', 'contract_research_subagents_enabled')
        if job.get('native_subagents') is False:
            return prompts.load('role_w', 'contract_research_subagents_disabled')
        return prompts.load('role_w', 'contract_research_subagents_default')
    if advisory_assessment(job):
        return prompts.load('role_a', 'contract_advisory_assessment')
    if scope == 'delivery_review':
        from . import delivery_review
        if delivery_review.rework_reason(job) is not None:
            return prompts.load('role_a', 'contract_delivery_review_closed')
        handoff = job.get('assessment_handoff') or {}
        bound = job['evidence_return']  # purpose() already validated this immutable binding.
        resume_closed = delivery_review.rework_reason(job, action='resume_research') is not None
        correction_closed = (bound['corrections_used'] != 0
            or delivery_review.rework_reason(job, action='continue_w') is not None)
        routing_section = (
            'delivery_return_routing_correction_only' if resume_closed
            else 'delivery_return_routing_resume_only' if correction_closed
            else 'delivery_return_routing_full'
        )
        if review_phase == 'unknown':
            phase = DELIVERY_REVIEW_CURRENT_EVIDENCE
        elif handoff.get('reassessment') or bound['corrections_used'] == 1 or review_phase == 'reassessment':
            phase = DELIVERY_REASSESSMENT_CONVERGENCE
        elif review_phase == 'initial' or (review_phase is None and bound['step'] == 1 and job.get('fork_source') is None):
            phase = DELIVERY_HIGH_LEVERAGE_GAPS
        else:
            phase = DELIVERY_REVIEW_CURRENT_EVIDENCE
        return prompts.render('role_a', 'contract_delivery_review_open', phase=phase,
            return_routing=prompts.load('role_a', routing_section))
    if scope == 'delivery_correction':
        owner = job.get('worker_delivery_owner') is True
        subagents = job.get('native_subagents') is True
        section = (
            'contract_delivery_correction_owner_subagents' if owner and subagents
            else 'contract_delivery_correction_owner' if owner
            else 'contract_delivery_correction_subagents' if subagents
            else 'contract_delivery_correction'
        )
        return prompts.load('role_w', section)
    if role == 'A' and scope == 'protected_closeout':
        return prompts.load('role_a', 'contract_protected_closeout')
    if role == 'H':
        section = 'contract_worker_consultation' if scope == 'worker_consultation' else 'contract_default'
        return prompts.load('role_h', section)
    if role == 'W':
        return _BOUNDED_SUBAGENT_GUARDRAIL if job.get('native_subagents') is True else ''
    if role == 'A':
        if scope == 'formal_review':
            return prompts.load('role_a', 'contract_formal_review')
        if scope == 'closeout':
            return prompts.load('role_a', 'contract_closeout')
        # Ordinary advice was handled above. A returning for a correction
        # has a specific control request and its own frozen action menu.
        return prompts.load('role_a', 'contract_correction')
    return ''


def policy(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT):
        raise ValueError('Guidance requires exact H/W/A/E scientific text')
    if any(not isinstance(text, str) or not text.strip() for text in value.values()):
        raise ValueError('Role guidance must contain scientific text')
    if sum(len(text.encode()) for text in value.values()) > MAX_BYTES:
        raise ValueError('All scientific role guidance exceeds its frozen byte bound')
    return {role: value[role] for role in DEFAULT}


def continue_wait():
    return prompts.load('transitions', 'continue_wait')


def consultation_return(requester_step, advice_step):
    return prompts.render(
        'transitions',
        'consultation_return',
        requester_step=f'{requester_step:03d}',
        advice_step=f'{advice_step:03d}',
    )


def delivery_correction(step, request, instruction, *, include_request=True, worker_delivery_owner=False):
    question_clause = (
        prompts.render(
            'transitions',
            'delivery_correction_question',
            question=request['question'],
            change_criterion=request['change_criterion'],
        )
        if include_request
        else prompts.load('transitions', 'delivery_correction_question_fallback')
    )
    section = 'delivery_correction_owner' if worker_delivery_owner else 'delivery_correction'
    return prompts.render(
        'transitions',
        section,
        step=f'{step:03d}',
        question_clause=question_clause,
        instruction=instruction,
    )


def resume_research(step, request, instruction, *, include_request=True, worker_delivery_owner=False, worker_review_consultation=True):
    question_clause = (
        prompts.render(
            'transitions',
            'resume_research_question',
            question=request['question'],
            change_criterion=request['change_criterion'],
        )
        if include_request
        else prompts.load('transitions', 'resume_research_question_fallback')
    )
    section = 'resume_research_owner' if worker_delivery_owner else 'resume_research'
    consultation_roles = 'H/A/E' if worker_review_consultation else 'H/E'
    review_note = (
        '' if not worker_review_consultation else
        ' Use review only for a concrete unanswered decision-changing question.'
        if worker_delivery_owner else
        ' Use review only for a concrete unanswered question whose answer could change the decision.'
    )
    return prompts.render(
        'transitions',
        section,
        step=f'{step:03d}',
        question_clause=question_clause,
        consultation_roles=consultation_roles,
        review_note=review_note,
        instruction=instruction,
    )


def delivery_reassessment(instruction):
    return prompts.render('transitions', 'delivery_reassessment', instruction=instruction)


def pre_delivery_assessment(instruction, *, ordinary_request=False):
    section = 'pre_delivery_assessment_ordinary' if ordinary_request else 'pre_delivery_assessment'
    return prompts.render('transitions', section, instruction=instruction)


def worker_assessment(step, instruction, *, ending, control_outcome):
    source = f'inputs/parents/{step:03d}/conclusion.json'
    request_clause = (
        ' ' + prompts.render('transitions', 'worker_own_request', instruction=instruction)
        if instruction
        else ''
    )
    parts = [
        prompts.render(
            'transitions',
            'worker_assessment',
            source=source,
            request_clause=request_clause,
        )
    ]
    if ending:
        parts.append(prompts.render('transitions', 'worker_assessment_ending', reason=ending['reason']))
    delivery = control_outcome.get('worker_delivery') or {}
    if delivery.get('status') == 'partial':
        parts.append(prompts.render('transitions', 'worker_assessment_partial', reason=delivery['reason']))
        if delivery.get('missing'):
            parts.append(
                prompts.render(
                    'transitions',
                    'worker_assessment_partial_missing',
                    items=', '.join(delivery['missing']),
                )
            )
        if delivery.get('blocked'):
            parts.append(
                prompts.render(
                    'transitions',
                    'worker_assessment_partial_blocked',
                    items=', '.join(delivery['blocked']),
                )
            )
    elif not ending and control_outcome.get('stage_end_reason') == 'continuation_unavailable':
        parts.append(prompts.load('transitions', 'worker_assessment_continuation_unavailable'))
    return ' '.join(parts)


def worker_handoff(step, instruction):
    request_clause = (
        ' ' + prompts.render('transitions', 'worker_handoff_request', instruction=instruction)
        if instruction
        else ''
    )
    return prompts.render(
        'transitions',
        'worker_handoff',
        step=f'{step:03d}',
        request_clause=request_clause,
    )


def final_report():
    return prompts.load('transitions', 'final_report')


def worker_consultation(step, instruction, *, question, intent, same_session):
    request_clause = (
        ' ' + prompts.render('transitions', 'worker_own_request', instruction=instruction)
        if instruction
        else ''
    )
    question_clause = (
        ' ' + prompts.render('transitions', 'worker_consultation_question', question=question)
        if question
        else ''
    )
    session_note = prompts.load(
        'transitions',
        'worker_consultation_same_session' if same_session else 'worker_consultation_new_session',
    )
    if intent == 'revise_h':
        return prompts.render(
            'transitions',
            'worker_consultation_revise_h',
            step=f'{step:03d}',
            request_clause=request_clause,
            question_clause=question_clause,
            session_note=session_note,
        )
    if intent == 'extract':
        return prompts.render(
            'transitions',
            'worker_consultation_extract',
            step=f'{step:03d}',
            request_clause=request_clause,
            question_clause=question_clause,
            session_note=session_note,
        )
    review_clause = (
        ' ' + prompts.load('transitions', 'worker_consultation_review_note')
        if intent == 'review'
        else ''
    )
    return prompts.render(
        'transitions',
        'worker_consultation_default',
        step=f'{step:03d}',
        request_clause=request_clause,
        question_clause=question_clause,
        review_clause=review_clause,
        session_note=session_note,
    )


def advisory_return(step):
    return prompts.render('transitions', 'advisory_return', step=f'{step:03d}')


def extraction_return(step, requester_step):
    return prompts.render(
        'transitions',
        'extraction_return',
        step=f'{step:03d}',
        requester_step=f'{requester_step:03d}',
    )


def direction_reflection():
    return prompts.load('transitions', 'direction_reflection')


def unavailable_advice(requester_step, *, role, advice_step):
    return prompts.render(
        'transitions',
        'unavailable_advice',
        requester_step=f'{requester_step:03d}',
        role=role,
        advice_step=advice_step,
    )


def correction_reconsideration(reason, step):
    return '\n' + prompts.render('transitions', 'correction_reconsideration', reason=reason, step=step)


def decision_clarification(reason):
    return prompts.render('transitions', 'decision_clarification', reason=reason)


def author_control_correction(reason):
    return prompts.render('transitions', 'author_control_correction', reason=reason)


def optional_route_reconsideration(reason):
    return prompts.render('transitions', 'optional_route_reconsideration', reason=reason)
