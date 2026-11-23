"""Control-owned waiting for the original managed execution, not a native retry."""
import json
from pathlib import Path
import time

from scidiscovery.operations.execution import PENDING_EXECUTION_STATES, execution_status
from . import budget_limits, configuration_updates
from . import budget, contracts as c, execution, experiments as e, checkpoint, experiment_client

POLL_SECONDS = 1.
NAME = 'execution-wait.json'
WAKE_PREVIEW_BYTES = 4096


class ExecutionWaiting(Exception):
    def __init__(self, reason='managed_execution_pending'):
        self.reason=reason
        super().__init__(reason)


def capability(root,job):
    """Describe frozen wake permission without claiming a usable native session."""
    from . import continuation
    limits=c.settings(Path(root),job).get('resume_policy')
    allowed=continuation.wake_allowed(limits)
    return dict(wake_authorized=allowed,
        unavailable_reason=None if allowed else ('worker_resume_unsupported' if limits is None else 'worker_execution_wake_unauthorized'),
        instruction=('Follow each executor response handoff.action and instruction; pending is not terminal. '
            'Wake requires frozen permission, the original W task and cumulative shared budget, checked at runtime. '
            'An unavailable optional session uses a new context with the saved checkpoint and verified original results. '
            'After consuming verified terminal results, continue that task; distinct follow-up experiments require normal admission. '
            'Output repair remains a separate JSON-only turn and cannot start scientific execution. '
            'If wake is unavailable, report that limitation before choosing asynchronous work. '
            'Unknown submissions require same-call reconciliation, never resubmission.'))


def _handoff_state(state):
    """Accept native states and canonical facts without demoting verified facts."""
    return state if isinstance(state,str) and state in {'known_success','known_failed'} else execution_status(state)


def handoff_action(state,*,original_bound,query,wake_authorized,terminal_verified=False):
    """One rule for executor hints and host monitoring; strings grant nothing."""
    state=_handoff_state(state)
    if not original_bound:return 'reconcile_or_stop'
    if state in {'known_success','known_failed'}:
        return 'consume_terminal' if terminal_verified else 'reconcile_or_stop'
    if state in PENDING_EXECUTION_STATES and query:
        return 'return_control' if wake_authorized else 'poll_original'
    return 'reconcile_or_stop'


def handoff(config,result,command,call_id=None):
    """A replaceable next-step hint, derived from host originals and returned state."""
    same_turn=False
    def hint(action,reason,instruction,**fields):
        return dict(action=action,reason=reason,instruction=instruction,
            **(dict(call_id=call_id) if call_id is not None else {}),
            **(dict(same_turn_wait=True) if same_turn else {}),**fields)
    stop=lambda reason:hint('reconcile_or_stop',reason,
        'Reconcile this same original call once if supported, or report the unresolved obstacle. Never blindly poll, rerun or resubmit.')
    if result.get('accepted') is False and result.get('status')=='caller_error':
        return dict(action='correct_request',reason='execution_not_accepted',
            instruction=('This request was not accepted; there is no original call from this request to look up. '
                'Correct the reported arguments or inputs, then submit the corrected request. '
                'Preserve any separately accepted original call and its unresolved status; never resubmit it.'))
    if (result.get('accepted') is False and result.get('status')=='review_required'
            and result.get('reason') in {'worker_progress_review_due',
                'worker_context_review_due','worker_context_observation_unknown'}):
        context=result['reason'] in {'worker_context_review_due','worker_context_observation_unknown'}
        route=('The context must rotate; this is not a request for scientific critique. '
            'Return normal scientific JSON with stage_intent=handoff and a complete research_memory for the next W. '
            if context else
            'A routine direction reflection is due for this W stage. '
            'Return normal scientific JSON with stage_intent=continue for the existing assessment route. '
            'Use stage_intent=review only if you have your own concrete, nonblank consultation_question for A; do not invent one to satisfy this notice. ')
        return hint('finalize_response',result['reason'],
            'This new execution was not accepted. '+route+
            'Consume verified results from separately accepted original calls; reconcile or wait for those same calls as required. '
            'Retain findings, uncertainty and any unresolved original-call limitations; an unknown observation alone does not prevent handoff. '
            'Do not submit another batch, repair this request, rerun or resubmit accepted calls.')
    if (result.get('accepted') is False
            and (result.get('status'),result.get('reason')) in {
                ('budget_exhausted','shared_time_exhausted'),
                ('budget_exhausted','shared_budget_exhausted'),
                ('budget_unavailable','shared_usage_unknown')}):
        return dict(action='finalize_response',reason=result['reason'],
            instruction=('Return normal scientific JSON now. Stop new execution requests, preparation, review requests and polling. '
                'Preserve existing code, design and evidence; report that this requested execution was not performed and state the unmet goal and limitations. '
                'Preserve any separately accepted original call and its unresolved status; never resubmit it. '
                + ('The host applies the original budget and FINAL policy.' if result['status']=='budget_exhausted' else
                   'Shared usage remains unknown; do not report zero usage, exhausted balance, successful completion or an automatic FINAL decision.')))
    if result.get('accepted') is False and result.get('status') in {'known_not_started','review_required','unresolved'}:
        return dict(action='reconcile_or_stop',reason='execution_not_accepted',
            instruction='This request was not accepted. Resolve the reported admission, input or local cleanup issue before another request; preserve any separately reported original call.')
    if not isinstance(config,dict):return stop('original_configuration_unavailable')
    call_id=result.get('call_id',call_id)
    if not isinstance(call_id,str):return stop('original_call_unavailable')
    refused=(result.get('accepted') is True and result.get('status') in {'unavailable','review_required'})
    if result.get('status') in {'unavailable','unresolved','integrity_error','caller_error','known_not_started','review_required'} and not refused:
        return stop('original_response_unavailable')
    try:
        records=e.Records(config);records.accepted(call_id)
        original=e.original_configuration(config,call_id)
        query=original['execution_interface']['capabilities']['query']
        same_turn=experiment_client.supports_same_turn_wait(original['execution_interface'])
        state=_handoff_state(result.get('state',result.get('status')));verified=False
        observed=e._retained_observation(config,call_id)
        if observed is not None:
            state=observed['status'];verified=True
        elif refused:
            return hint('reconcile_or_stop','original_operation_unavailable',
                'The requested operation was not performed and no verified retained terminal result is available. Report the local preflight, interface loading, capability or permission obstacle for this same accepted call; never rerun or resubmit it.')
        elif state=='unknown' and command not in {'collect','cancel'}:
            return stop('original_state_unknown')
        elif command=='cancel':
            # Cancellation acknowledgement is not the original execution state.
            state='unknown'
        external=records.external(call_id)
        from . import continuation
        root=experiment_client.root_for_configuration(config,allow_standalone=True)
        wake=False
        if root is not None and external is not None:
            step=original['scope']['step'];job=c.read(c.regular(root/'jobs'/f'{step:03d}.json'))
            limits=c.settings(root,job).get('resume_policy')
            current=execution.record(root,step)
            intent=c.read(c.regular(current/'native-intent.json'))
            if (job['role']=='W' and continuation.wake_allowed(limits)
                    and original.get('native_attempt')==dict(number=len(execution.records(root,step))-1,
                        execution_key=execution.identity(root,step))
                    and intent.get('task_ref')==c.record_ref(root/'jobs'/f'{step:03d}.json')):
                wake=True
        action=handoff_action(state,original_bound=external is not None,query=query,
            wake_authorized=wake and not same_turn,terminal_verified=verified)
        if action=='consume_terminal':
            failure=observed.get('public_result',{}).get('author_file_error')
            if failure is not None:
                log=f'work/retained-experiments/{call_id}/outputs/'+failure['log_name']
                return hint(action,'author_file_error',
                    failure['diagnostic']+'. Read '+log+'. Decide whether author-file closeout needs correction. '
                    'Reuse retained results; do not retrain, rerun completed experiments or copy retained originals again. '
                    'Only original permissions and budget apply. Preserve the failed call and scientific limitations. '
                    'You own candidate suitability: rejecting every candidate is valid. If no further correction is warranted or available, set stage_intent=decision and state any blocker.',
                    author_file_error={key:failure[key] for key in ('error','errno','diagnostic')}|dict(log=log))
            return hint(action,'original_terminal_verified',
                'Read this verified original terminal result and retained outputs; interpret their scientific meaning and limitations. Do not resubmit.')
        if action=='return_control':
            return hint(action,'host_wait_authorized',
                'Return normal scientific JSON now with this pending original call and limitations. The host monitors this same call; wake retains the original task, permissions and budget.')
        if action=='reconcile_or_stop':return stop('original_terminal_unverified' if state in {'known_success','known_failed'} else 'original_state_or_query_unavailable')
        review=result.get('feedback',{}).get('review',{})
        if review.get('requested') is True and review.get('enforced') is True:
            return hint('finalize_response',review.get('reason'),
                'Return normal scientific JSON now for the host review boundary. Stop polling this original call. '
                'Preserve its exact identity, pending status, findings and unresolved limitations for the existing host route. '
                'This boundary does not establish completion or scientific qualification; never rerun or resubmit the call.')
        if same_turn:
            return hint(action,'same_turn_wait',
                'Wait and query only this original call in the current W turn. The helper polls outside its submission lock in bounded segments. '
                'At a segment boundary continue with exp query --call-id '+call_id+'; use --wait-seconds 0 for an immediate receipt when dispatching concurrent calls. '
                'A native terminal state requires collect or reconcile and verified retained originals before consumption. '
                'At the original deadline or host stop preserve this call and return normal scientific JSON; never rerun or resubmit.',
                poll_interval_seconds=1.)
        return hint(action,'host_wake_unavailable',
            'Query only this same original call in this native turn while pending and queryable. Use poll_interval_seconds as an initial interval; if the state is unchanged, space queries farther apart to match expected completion, within the original finite external-call deadline. Query sooner when a status-change notification arrives. Do not repeat unchanged status text. Stop when handoff changes, an original resource boundary or host stop is reached. Shared soft targets do not terminate this accepted node; reported usage is a lower bound and unknown coverage is not zero usage. Shared ceilings are checked before the next node or wake. At an actual stop, return normal scientific JSON with the pending limitation; never rerun or resubmit this call.',
            poll_interval_seconds=10.)
    except (OSError,ValueError,KeyError,TypeError):
        return stop('original_handoff_unverified')


def _config(root,job,accepted):
    number=accepted['native_attempt']['number']
    path=execution.record(root,job['step'],number)/'experiment-config.json'
    config=c.read(c.regular(path))
    records=e.Records(config)
    if (config['execution_interface']!=accepted['interface'] or config['scope']!=accepted['scope']
            or records.accepted(accepted['call_id'])!=accepted):
        raise e.IntegrityError('Waiting execution differs from its frozen host owner')
    return path,config


def validate(root,job,record):
    value=c.read(c.regular(record/NAME,limit=None))
    if (value['job_ref']!=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json')
            or value['checkpoint_ref']!=c.record_ref(c.regular(record/'checkpoint.json'))
            or value['outcome_ref']!=c.record_ref(c.regular(record/'native-outcome.json'))):
        raise e.IntegrityError('Execution waiting checkpoint changed')
    if not isinstance(value['calls'],list) or not value['calls']:
        raise e.IntegrityError('Execution waiting requires original calls')
    seen=set()
    for item in value['calls']:
        for key in ('accepted','submission','config'):
            if e.proof(item[key]['path'])!=item[key]:raise e.IntegrityError('Waiting execution original changed')
        accepted=c.read(Path(item['accepted']['path']))
        path,config=_config(root,job,accepted)
        if (str(path)!=item['config']['path'] or accepted['call_id'] in seen
                or e.Records(config).external(accepted['call_id'])!=item['external_run_id']):
            raise e.IntegrityError('Waiting execution identity changed')
        seen.add(accepted['call_id'])
    return value


def before_seal(root,job,record,*,inventory):
    """Only original bound execution facts may suspend a successful W turn."""
    if job['role']!='W':return
    outcome=inventory.native_outcome
    raw=record/'science-output.json'
    if outcome.get('output_status')=='missing' or not raw.is_file() or raw.is_symlink():return
    if (type(outcome.get('returncode')) is not int or outcome.get('returncode')!=0 or outcome.get('stop_reason')
            or outcome.get('usage',{}).get('unknown_steps') and not budget.native_completion_known(outcome, configuration_updates.for_job(root, job))
            or outcome.get('raw_ref')!=c.file_ref(c.regular(record/'science-output.json'))):return
    # The owner already accepted this ending against the exact stopped native
    # originals. Its observation cutoff stays frozen across seal reentry; a
    # second query cannot replace that fact or rewrite its control reason.
    if inventory.stage_end is not None:return
    if (record/NAME).exists():
        validate(root,job,record)
        raise ExecutionWaiting()
    root=Path(root)
    calls=[]
    for row in inventory.managed_calls:
        metadata=inventory.managed_call_metadata[row['call_id']]
        accepted=metadata['accepted']
        # The inventory owns the stopped W's accepted observation cutoff. A
        # terminal published afterward must still be delivered to another W
        # turn, even if the file now exists; the wait owner accepts it below.
        if metadata['observed'] is not None:continue
        path,config=_config(root,job,accepted)
        directory=e.Records(config).directory(row['call_id'])
        external=e.Records(config).external(row['call_id'])
        if external is None:continue
        if not config['execution_interface']['capabilities']['query']:continue
        try:
            adapter=e.load(config)
            details=adapter.status_details(row['call_id'])
            state=execution_status(details.get('state'))
        except e.IntegrityError:raise
        except Exception as error:
            note=e._diagnostic(error,'Original execution status query failed',config=config,detail=True)
            _retain_unresolved_execution(root,job,record,'managed_execution_operation_failed',inventory=inventory,
                public_error=dict(call_id=directory.name,code=type(error).__name__,diagnostic=note))
            return
        if state not in PENDING_EXECUTION_STATES and state not in {'known_success','known_failed'}:
            if isinstance(details.get('public_error'),dict):
                _retain_unresolved_execution(root,job,record,'managed_execution_status_unknown',inventory=inventory,
                    public_error=_unknown_error(directory.name,details))
                return
            continue
        # Publish the waiting owner before the first terminal collection. A
        # crash after collection can then reuse that exact observation instead
        # of mistaking it for a result consumed by the already-stopped W.
        calls.append(dict(accepted=e.proof(directory/'accepted.json'),submission=e.proof(directory/'submission.json'),
            config=e.proof(path),external_run_id=external,observed_state=details['state']))
    if not calls:return
    from . import worker_delivery
    worker_delivery.writers_stopped(root,job,record)
    if inventory.checkpoint is None:raise e.IntegrityError('Owner checkpoint is unavailable')
    value=dict(job_ref=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json'),
        checkpoint_ref=c.record_ref(record/'checkpoint.json'),outcome_ref=c.record_ref(record/'native-outcome.json'),calls=calls)
    c.write(record/NAME,value);(record/NAME).chmod(0o400)
    raise ExecutionWaiting()


def pending(root):
    """Read-only clock classification; no backend query and no new authority."""
    from . import execution_recovery,accepted_budget
    if execution_recovery.pending(root,live_only=True):return True
    current=accepted_budget.read(root).current_job
    if current is None or current['status']=='sealed' or current['native_record'] is None:return False
    job=c.read(Path(root)/'jobs'/f'{current["step"]:03d}.json')
    record=Path(root)/current['native_record']
    if not (record/NAME).exists():return False
    value=validate(root,job,record)
    if (record/'stage-end.json').exists():return False
    for item in value['calls']:
        path=Path(item['accepted']['path']).parent/'execution-observation.json'
        if not path.exists():return True
        accepted=c.read(Path(item['accepted']['path']));_,config=_config(root,job,accepted)
        e.verify_observation(c.read(path),lambda proof:Path(proof['path']),interface=config['execution_interface'])
    return False


def _unknown_error(call,details):
    supplied=details.get('public_error')
    if isinstance(supplied,dict) and isinstance(supplied.get('diagnostic'),str) and supplied['diagnostic'].strip():
        return dict(supplied,call_id=call,code=supplied.get('code') or 'original_state_unknown',diagnostic=supplied['diagnostic'])
    return dict(call_id=call,code='original_state_unknown',
        diagnostic='This same accepted call has no known execution state or verified terminal result. Reconcile the original call; never resubmit it.')


def _retain_unresolved_execution(root,job,record,reason,*,inventory,public_error,work_exit_reason=None):
    """Publish the already-stopped owner's error without recursive sealing."""
    from . import execution_facts, public_output
    clean=public_output.cleaner(root,inventory.policy)
    original=inventory.managed_call_metadata[public_error['call_id']].get('public_error') or {}
    merged=dict(original,**public_error)
    merged.update(code=clean(str(public_error['code']),128) or 'original_operation_unavailable',
        diagnostic=clean(public_error['diagnostic'],2048) or
            'The original operation supplied no readable public diagnostic; its result remains unconfirmed.')
    normalized=execution_facts._public_error(merged) or {}
    normalized.setdefault('code','original_operation_unavailable')
    normalized.setdefault('diagnostic','The original operation supplied no readable public diagnostic; its result remains unconfirmed.')
    public_error=dict(call_id=public_error['call_id'],**normalized)
    while len(checkpoint._bytes(public_error))>4096:
        # JSON escaping can exceed the envelope even when UTF-8 text fits.
        # Presentation capacity cannot prevent the original call's handoff.
        diagnostic=public_error['diagnostic'].encode('utf-8')
        public_error=dict(public_error,diagnostic_truncated=True,diagnostic=diagnostic[:len(diagnostic)//2].decode('utf-8',errors='ignore')+
            ' [Diagnostic truncated; the original host diagnostic is retained.]')
    work_exit=None
    if work_exit_reason is not None and inventory.payload is not None:
        from . import worker_delivery
        delivery=worker_delivery.assessment(root,inventory.job,inventory.payload,record,inventory=inventory)
        if delivery['status']=='incomplete':
            work_exit=worker_delivery.authorize_exit(root,inventory.job,record,work_exit_reason)
    checkpoint.end_stage(root,inventory.job,record,reason,inventory=inventory,
        public_error=public_error,work_exit=work_exit)
    # Mutations pass their new accepted fact forward. The seal consumer must
    # not reopen this just-published diagnostic or query the original again.
    view=inventory.execution_fact_view
    rows=[dict(row,public_error={key:value for key,value in public_error.items() if key!='call_id'})
        if row['call_id']==public_error['call_id'] else row for row in view.get('calls',[])]
    inventory.execution_fact_view=execution_facts.with_rows(view,rows)
    inventory.managed_call_metadata[public_error['call_id']]['public_error']=public_error


def _end_unresolved_wait(root,job,record,reason,*,states,public_error,work_exit_reason=None):
    """Hand the stopped author's exact output and unresolved calls onward."""
    from . import execution_wait_monitor
    execution_wait_monitor.record_poll(root,job['step'],states)
    inventory=c.accept_current_inventory(root,job['step'])
    _retain_unresolved_execution(root,job,record,reason,inventory=inventory,public_error=public_error,
        work_exit_reason=work_exit_reason)
    return _seal_ended_wait(root,job['step'],inventory)


def _seal_ended_wait(root,step,inventory):
    from . import continuation
    if (root/'pause.request').exists():
        raise ExecutionWaiting('paused_before_execution_wake')
    return continuation.seal_or_repair(root,step,inventory=inventory)


def check_ended_admission(root,inventory):
    ending=inventory.stage_end
    if ending is None or not ending['reason'].startswith('managed_execution_'):return
    if (root/'pause.request').exists():raise ExecutionWaiting('paused_before_execution_wake')
    if inventory.policy.get('wall_deadline') is None and ending['reason']!='managed_execution_wake_budget_unavailable':
        return
    from . import native
    limits=budget.snapshot(root)
    if budget_limits.reached(limits['seconds_remaining']):
        raise budget.NodeBudgetUnavailable('wall_limit')
    meter=native.usage(root)
    reserve=budget.delivery_reserve(inventory.policy) or dict(tokens=0,seconds=0,steps=0)
    if budget.shared_continuation_blocked(limits,meter.get('accounted_tokens',meter['observed_tokens']),
            budget.used_steps(root),reserve):
        raise budget.NodeBudgetUnavailable('worker_resume_budget_unavailable')


def wait_and_wake(root,step):
    """The owning run process monitors without native turns; restart uses the same facts."""
    root=Path(root);job=c.read(root/'jobs'/f'{step:03d}.json');record=execution.record(root,step)
    value=validate(root,job,record)
    from . import continuation
    from . import execution_wait_monitor
    if (record/'stage-end.json').exists() or (record/'stage-end.json').is_symlink():
        inventory=c.accept_current_inventory(root,step)
        if inventory.stage_end is None:
            raise e.IntegrityError('Managed wait lost its original stage ending')
        return _seal_ended_wait(root,step,inventory)
    accounting_checked=set()
    while True:
        terminals=[];has_pending=False;states={}
        for item in value['calls']:
            accepted=c.read(Path(item['accepted']['path']));_,config=_config(root,job,accepted)
            path=Path(item['accepted']['path']).parent/'execution-observation.json'
            if path.exists():
                observed=c.read(path)
                e.verify_observation(observed,lambda proof:Path(proof['path']),interface=config['execution_interface'])
                if path not in accounting_checked:
                    e.reconcile_verified_observation(config,None,accepted['call_id'],observed)
            else:
                if not config['execution_interface']['capabilities']['query']:
                    states[accepted['call_id']]='unknown'
                    _end_unresolved_wait(root,job,record,'managed_execution_query_unavailable',states=states,
                        public_error=dict(call_id=accepted['call_id'],code='query_unavailable',
                            diagnostic='The original execution interface cannot query this accepted call. Its result remains unresolved; never resubmit it.'))
                    return
                try:
                    adapter=e.load(config)
                    # A terminal already seen by the wait producer need not be
                    # queried again; collection independently binds its exact
                    # result and receipts to this original call.
                    saved_state=item.get('observed_state')
                    details=(dict(state=saved_state) if execution_status(saved_state) in {'known_success','known_failed'}
                        else adapter.status_details(accepted['call_id']))
                    state=execution_status(details.get('state'))
                except e.IntegrityError:raise
                except Exception as error:
                    note=e._diagnostic(error,'Original execution status query failed',config=config,detail=True)
                    states[accepted['call_id']]='unknown'
                    _end_unresolved_wait(root,job,record,'managed_execution_operation_failed',states=states,
                        public_error=dict(call_id=accepted['call_id'],code=type(error).__name__,diagnostic=note))
                    return
                states[Path(item['accepted']['path']).parent.name]=state
                action=handoff_action(state,original_bound=True,query=True,wake_authorized=True)
                if action=='return_control':has_pending=True;continue
                if state not in {'known_success','known_failed'}:
                    # The stopped W has already returned its scientific JSON.
                    # Losing an external observation cannot force that author
                    # to keep ownership forever or authorize another turn.
                    # Seal its honest original contribution and let the next
                    # role reason from the retained same-call unknown facts.
                    _end_unresolved_wait(root,job,record,'managed_execution_status_unknown',states=states,
                        public_error=_unknown_error(accepted['call_id'],details))
                    return
                try:observed=e.record_observation(config,adapter,accepted['call_id'],status_details=details)
                except e.IntegrityError:raise
                except Exception as error:
                    note=e._diagnostic(error,'Original execution terminal observation failed',config=config,detail=True)
                    _end_unresolved_wait(root,job,record,'managed_execution_operation_failed',states=states,
                        public_error=dict(call_id=accepted['call_id'],code=type(error).__name__,diagnostic=note))
                    return
                if observed is None:
                    _end_unresolved_wait(root,job,record,'managed_execution_terminal_unverified',states=states,
                        public_error=dict(call_id=accepted['call_id'],code='terminal_observation_unverified',
                            diagnostic='The reported terminal state has no verified original terminal result and retained output receipts. Preserve the same call and its unconfirmed result; never resubmit it.'))
                    return
            # A restart retries accounting. Waiting for another original in
            # this invocation need not remeasure or repeat diagnostics.
            accounting_checked.add(path)
            if handoff_action(observed['status'],original_bound=True,query=config['execution_interface']['capabilities']['query'],
                    wake_authorized=True,terminal_verified=True)!='consume_terminal':
                _end_unresolved_wait(root,job,record,'managed_execution_terminal_unverified',states=states,
                    public_error=dict(call_id=accepted['call_id'],code='terminal_observation_unverified',
                        diagnostic='The retained observation does not qualify as a verified terminal result for the same original call. Preserve its limitations; never resubmit it.'))
                return
            terminals.append(e.proof(path))
            states[Path(item['accepted']['path']).parent.name]=observed['status']
        execution_wait_monitor.record_poll(root,step,states)
        # An uncertain original above ends this wait without any wake. Check
        # wake permission only for calls whose known state can justify it.
        limits=budget.snapshot(root)
        wall_bounded=limits.get('wall_deadline_bounded',False)
        if wall_bounded and (root/'pause.request').exists():
            raise ExecutionWaiting('paused_before_execution_wake')
        remaining=limits['seconds_remaining']
        if wall_bounded and budget_limits.reached(remaining):
            reason='managed_execution_wait_deadline' if has_pending else 'managed_execution_terminal_wake_deadline'
            call_id=next((call for call,state in states.items() if state in PENDING_EXECUTION_STATES),
                Path(value['calls'][0]['accepted']['path']).parent.name)
            _end_unresolved_wait(root,job,record,reason,states=states,work_exit_reason='wall_limit',
                public_error=dict(call_id=call_id,code=reason,diagnostic=(
                    'The research wall deadline ended this stopped W wait. Retain the exact original call and its unresolved result; never resubmit it.'
                    if has_pending else
                    'The research wall deadline prevents a W wake. Retain the verified original terminal observation for final assessment; do not replay or start new work.')))
            return
        continuation.validate_wake_policy(root,step)
        if (root/'pause.request').exists():raise ExecutionWaiting('paused_before_execution_wake')
        if budget_limits.reached(remaining):
            raise ExecutionWaiting('managed_execution_wait_deadline' if has_pending else 'managed_execution_terminal_wake_deadline')
        if not has_pending:
            try:
                continuation.wake_start(root,step,terminals)
            except budget.NodeBudgetUnavailable as error:
                if error.reason!='worker_resume_budget_unavailable':raise
                reason='managed_execution_wake_budget_unavailable'
                _end_unresolved_wait(root,job,record,reason,states=states,work_exit_reason=error.reason,
                    public_error=dict(call_id=Path(value['calls'][0]['accepted']['path']).parent.name,
                        code=reason,diagnostic='Shared budget prevents a W wake. Retain verified original terminal results for final assessment; never replay them.'))
            return
        budget.transition(root,'waiting','managed_execution_pending')
        remaining=budget.snapshot(root)['seconds_remaining']
        time.sleep(POLL_SECONDS if remaining is None else min(POLL_SECONDS,max(0.,remaining)))


def _wake_preview(root,prefix,status,result,outputs,*,max_bytes=WAKE_PREVIEW_BYTES):
    """Read a few already verified public outputs for a single original call."""
    from .worker_execution_bridge import _read_preview,_output_previews,OUTPUT_PREVIEW_BYTES,FAILED_OUTPUT_PREVIEW_BYTES
    row=dict(call_id=Path(prefix).name,status=status,result_path=prefix+'/result.json')
    if len(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode())<=768:
        row['result']=result
    def size(value):return len(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode())
    if max_bytes-size(row)<512:row.pop('result',None)
    descriptors=[dict(name=item.name,path=item.local_path,size_bytes=item.size_bytes,
        media_type=item.media_type) for item in outputs]
    def read(item,limit,tail):
        original=Path(item['path'])
        if not original.is_relative_to(root):return None
        return _read_preview(root,original.relative_to(root),item['size_bytes'],limit,tail=tail)
    failed=status=='known_failed'
    preview_bytes=FAILED_OUTPUT_PREVIEW_BYTES if failed else OUTPUT_PREVIEW_BYTES
    excerpts={item['name']:dict(text=item['text'],truncated=item['truncated'])
        for item in _output_previews(descriptors,read,
            lambda item,text,truncated:dict(name=item['name'],text=text,truncated=truncated),
            failed=failed,max_bytes=min(preview_bytes,max(0,max_bytes-size(row)-64)))}
    if excerpts:row['output_dir']=prefix+'/outputs';row['preview']=excerpts
    return row


def wake_packet(root,job,intent):
    """Present verified scientific results to the original W, with bounded navigation."""
    root=Path(root).absolute();rows=[];work=c.workspace(root,job['step'])
    inline=[];remaining=WAKE_PREVIEW_BYTES-128
    from . import shared_input_views
    shared_input_views.dynamic_root(root,work,'execution-results')
    from . import storage_policy as storage
    frozen=c.settings(root,job)
    context=storage.Deadline(65 if frozen['max_seconds'] is None else frozen['max_seconds'])
    inventory=storage.Inventory(frozen.get('storage_policy'),context=context)
    for proof in intent['execution_wake']['observations']:
        if e.proof(proof['path'])!=proof:raise e.IntegrityError('Execution wake observation original changed')
        observed=c.read(Path(proof['path']));directory=Path(proof['path']).parent
        completed=c.read(Path(observed['completed']['path']))
        shared_input_views.dynamic_root(root,work,'execution-results')
        accepted=c.read(c.regular(Path(observed['accepted']['path'])))
        prefix='work/execution-results/'+accepted['call_id']
        if type(job.get('worker_view_version')) is int and job['worker_view_version'] == 1:
            if e.proof(proof['path']) != proof:
                raise e.IntegrityError('Execution wake observation original changed')
            _,config=_config(root,job,accepted)
            e.verify_observation(observed,lambda item:Path(item['path']),interface=config['execution_interface'])
            result=e.scientific_result(config,accepted,completed,observed)
            destination=work/prefix/'result.json'
            if destination.exists():
                if c.read(c.regular(destination))!=result:raise e.IntegrityError('Execution wake public result changed')
            else:c.write(destination,result)
            outputs=[]
            descriptors=e.scientific_outputs(config,observed)
            for item in descriptors:
                inventory.entry();inventory.file(item.size_bytes)
                target=prefix+'/outputs/'+item.name
                outputs.append(dict(name=item.name,path=target))
            rows.append(dict(status=observed['status'],result=prefix+'/result.json',outputs=outputs,
                **(dict(native_state=observed['native_state']) if 'native_state' in observed else {})))
            if remaining>=256:
                summary=_wake_preview(root,prefix,observed['status'],result,descriptors,max_bytes=remaining-1)
                def size(row):return len(json.dumps(row,ensure_ascii=False,separators=(',',':')).encode())+1
                if size(summary)>remaining:summary.pop('preview',None)
                if size(summary)>remaining:summary.pop('result',None)
                used=size(summary)
                if used<=remaining:inline.append(summary);remaining-=used
            continue
        _,config=_config(root,job,accepted)
        e.verify_observation(observed,lambda item:Path(item['path']),interface=config['execution_interface'])
        outputs=[]
        for item in observed['outputs']:
            target=prefix+'/outputs/'+item['name']
            inventory.entry();inventory.file(item['size_bytes'])
            outputs.append(dict(name=item['name'],path=target))
        originals=[]
        for index,item in enumerate(observed['proofs'],1):
            target=prefix+f'/originals/{index:03d}'
            inventory.entry();inventory.file(item['size_bytes'])
            originals.append(target)
        rows.append(dict(status=observed['status'],original=prefix+'/result.json',outputs=outputs,native_originals=originals,
            **(dict(native_state=observed['native_state']) if 'native_state' in observed else {})))
    c.write(work/'work/execution-results.json',dict(executions=rows,
        limitation='Original execution facts only; interpret their scientific meaning and limitations. Do not resubmit these executions.'))
    return dict(executions=inline,omitted_count=len(rows)-len(inline)) if inline else None
