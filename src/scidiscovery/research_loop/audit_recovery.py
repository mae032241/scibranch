"""One pre-authorized control retry of a scratch-only audit, never promotion.

Every retry has an immutable intent/outcome and consumes the original shared
budget. An accepted retry without its outcome is unknown and cannot be replayed.
"""
from __future__ import annotations

import math
import os
import re

from . import budget, contracts as c, configuration_updates

AUDIT_STATUSES = {'audited', 'rejected', 'engineering_error', 'unclassified', 'unknown'}
CONTROL_CODES = {'audit_source_missing', 'audit_harness_unavailable', 'audit_process_failed',
                 'audit_transport_timeout', 'audit_output_capacity', 'audit_process_unavailable'}


def _read_intent(root, path):
    intent = c.read(c.regular(path))
    return _validate_intent(root, path, intent)


def _validate_intent(root, path, intent):
    settings = configuration_updates.for_job(root, intent)
    if (intent.get('settings_ref') != c.record_ref(root / 'settings.json')
            or intent.get('operation_id') != path.parent.name
            or type(intent.get('attempt')) is not int or intent['attempt'] != 1
            or intent.get('reason') not in CONTROL_CODES
            or not re.fullmatch('[0-9a-f]{64}',path.parent.name)
            or type(intent.get('max_seconds')) not in (int,float) or not math.isfinite(intent['max_seconds'])
            or not 0 < intent['max_seconds'] <= settings['delivery_policy']['submit_seconds']
            or type(intent.get('advance_seconds')) not in (int,float) or not math.isfinite(intent['advance_seconds'])
            or intent['advance_seconds']<0):
        raise ValueError('Audit engineering recovery identity changed')
    return intent


def _outcome(root, intent):
    path = root/'host-delivery/audit-recovery'/intent['operation_id']/'intent.json'
    outcome = path.with_name('outcome.json')
    value = c.read(c.regular(outcome)) if outcome.exists() else None
    if value is not None:
        if (value['intent_ref'] != c.record_ref(path) or value.get('recovery','none') not in {'none','author_repair','control_retry'}
            or value.get('status') not in AUDIT_STATUSES
                or type(value.get('cleanup_confirmed')) is not bool
                or not value['cleanup_confirmed'] and value['status']!='unknown'):
            raise ValueError('Audit engineering recovery outcome changed')
        process=path.with_name('process.json')
        if value.get('process_ref') is not None:
            if c.record_ref(c.regular(process))!=value['process_ref']:
                raise ValueError('Audit engineering recovery process changed')
            record=c.read(process)
            if record.get('phase')!='audit' or record.get('identity',{}).get('task_ref')!=intent['operation_id']:
                raise ValueError('Audit engineering recovery process identity changed')
        elif value['status']=='audited':raise ValueError('A completed engineering retry needs its process original')
    return value


def _fact(root, operation, *, head=None):
    """Read the accepted declaration and result of this exact original operation."""
    if not isinstance(operation, str) or not re.fullmatch('[0-9a-f]{64}', operation):
        raise ValueError('Audit engineering recovery identity changed')
    path = root/'host-delivery/audit-recovery'/operation/'intent.json'
    if head is None:
        if not path.exists():return None
        intent = _read_intent(root, path)
    else:
        intent = head.control_file(path)
        if intent is None:return None
        intent = _validate_intent(root,path,intent)
    return intent, _outcome(root, intent)


def intents(root):
    """Accepted retry declarations; outcome integrity is a separate result check."""
    for path in sorted((root / 'host-delivery/audit-recovery').glob('*/intent.json')):
        yield _read_intent(root, path)


def facts(root):
    for intent in intents(root):
        yield intent, _outcome(root, intent)


def blocked(root):
    from . import accepted_budget
    head = accepted_budget.read(root)
    active = head['active_audit']
    if active is None:return False
    fact = _fact(root, active['operation_id'], head=head)
    return fact is not None and (fact[1] is None or not fact[1]['cleanup_confirmed'])


def recover_preflight(root, operation):
    """Recover only a stopped retry which demonstrably never crossed its fence."""
    from . import controller,delivery,runtime
    from .candidate_audit import _save
    controller.require_writer(root)
    if not isinstance(operation, str) or not re.fullmatch('[0-9a-f]{64}', operation):
        raise ValueError('Audit engineering recovery identity changed')
    directory=root/'host-delivery/audit-recovery'/operation
    path=directory/'intent.json'
    if not path.exists():return None
    with c.record_writer(directory,blocking=False,exclusive=True):
        intent=_read_intent(root,path)
        if (intent.get('fence_protocol')!=1
                or runtime.process_matches(intent.get('owner',{}),operation)):
            return None
        outcome=directory/'outcome.json'
        if outcome.exists():
            return _outcome(root,intent)
        if (any((directory/name).exists() or (directory/name).is_symlink() for name in ('dispatch.json','process.json'))
                or delivery.leaf_refs(root,operation)!=intent.get('leaf_output')
                or intent.get('initial_result',{}).get('status')!='engineering_error'
                or intent['initial_result'].get('cleanup_confirmed') is not True):
            return None
        result=dict(status='engineering_error',note='audit_recovery_preflight_not_dispatched',cleanup_confirmed=True,
            **(dict(diagnostic=intent['initial_result']['diagnostic']) if 'diagnostic' in intent['initial_result'] else {}))
        _save(outcome,dict(intent_ref=c.record_ref(path),process_ref=None,**result))
        from . import accepted_budget
        accepted_budget.finish_audit(root,operation)
        return result


def run(root, spec, source, request, seconds, *, on_process=None, author_required=True, job=None, deadline=None):
    from pathlib import Path
    import time
    from . import budget, delivery, native, runtime
    from .candidate_audit import _save
    root = Path(root).resolve()
    deadline = deadline if deadline is not None else time.clock_gettime(time.CLOCK_BOOTTIME) + seconds

    def call(item, callback, *, retry=False):
        phase_request = dict(item, phase='audit')
        diagnostics, record_diagnostic = delivery._diagnostic_recorder(root, spec, phase_request)
        if deadline-time.clock_gettime(time.CLOCK_BOOTTIME)<=0:
            record_diagnostic(dict(message='TimeoutError: original audit deadline expired before leaf dispatch'))
            return dict(status='engineering_error',note='audit_transport_timeout',cleanup_confirmed=True,diagnostic=diagnostics[-1])
        try:
            if retry:
                _save(directory/'dispatch.json',dict(intent_ref=c.record_ref(intent_path),operation_id=request['operation_id']))
            else:
                from . import candidate_audit
                candidate_audit.mark_dispatch(root,job,request['operation_id'])
            value = delivery._call(spec, phase_request,
                max(0, deadline-time.clock_gettime(time.CLOCK_BOOTTIME)), on_process=callback,
                evidence=delivery.leaf_output(root), on_diagnostic=record_diagnostic, root=root)
        except delivery.DeliveryUnresolved as error:
            if not diagnostics:record_diagnostic(dict(message=type(error).__name__ + ': ' + error.code))
            if error.code == 'delivery_cleanup_unknown':
                return dict(status='unknown', note=error.code, cleanup_confirmed=False,diagnostic=diagnostics[-1])
            code = {'delivery_audit_timeout':'audit_transport_timeout',
                    'delivery_audit_capacity':'audit_output_capacity',
                    'delivery_audit_process_failed':'audit_process_failed','delivery_audit_process_unavailable':'audit_process_unavailable'}.get(error.code)
            if code is None:raise
            return dict(status='engineering_error', note=code, cleanup_confirmed=True,diagnostic=diagnostics[-1])
        problem = delivery._reply_problem(value, request, AUDIT_STATUSES, optional={'diagnostic', 'recovery'})
        if problem:
            if value is not None or not diagnostics:record_diagnostic(dict(message=problem))
            return dict(status='unclassified', note='audit_receipt_invalid', cleanup_confirmed=True,diagnostic=diagnostics[-1])
        if not diagnostics and 'diagnostic' in value:record_diagnostic(dict(message=value['diagnostic']))
        return dict(status=value['status'], note=value['note'], cleanup_confirmed=True,recovery=value.get('recovery','none'),
            **(dict(diagnostic=diagnostics[-1]) if diagnostics else {}))

    directory = root / 'host-delivery/audit-recovery' / request['operation_id']
    intent_path, outcome_path = directory/'intent.json', directory/'outcome.json'
    if intent_path.exists():
        # The caller's original intent normally prevents this path on restart.
        # Still refuse to reconstruct a successful scratch audit for promotion.
        diagnostics, record_diagnostic = delivery._diagnostic_recorder(root, spec, dict(request, phase='audit'))
        record_diagnostic(dict(message='An accepted audit retry already exists; its original outcome has not been collected by this call. Reconcile that exact original; no leaf was dispatched by this call.',
            reference=intent_path.relative_to(root).as_posix()))
        return dict(status='unknown', note='audit_recovery_already_accepted', cleanup_confirmed=False,diagnostic=diagnostics[-1]), request, deadline
    result = call(request, on_process)
    if result['status'] != 'engineering_error' or not result['cleanup_confirmed']:
        return result, request, deadline
    if result.get('recovery')=='author_repair':
        return result,request,deadline
    # Only framework transport failures have a pre-authorized control retry.
    # A provider declaration classifies diagnostics but cannot grant retries.
    if result['note'] not in CONTROL_CODES:
        return dict(result,status='unclassified',note='audit_engineering_reason_unclassified'),request,deadline
    limits, meter = budget.snapshot(root), native.usage(root)
    settings = delivery._settings(root, job)
    policy=settings['delivery_policy']
    reserved_seconds=policy['cleanup_seconds']+policy['confirm_seconds']
    if author_required:reserved_seconds+=policy['closeout_a']['max_seconds']+policy['submit_seconds']
    remaining=min(policy['submit_seconds'],limits['seconds_remaining']-reserved_seconds)
    reserved_steps=3 if author_required else 1
    if (remaining <= 0 or meter.get('blocking_unknown_steps', meter['unknown_steps']) or meter.get('accounted_tokens', meter['observed_tokens']) >= limits['max_tokens']
            or budget.used_steps(root)+1+reserved_steps > budget.effective_max_steps(root)):
        return result, request, deadline
    intent = dict(settings_ref=c.record_ref(root/'settings.json'), operation_id=request['operation_id'], attempt=1,
        candidate_id=request['candidate_id'], artifact_ref=request['artifact_ref'],
        object_refs=request['object_refs'], reason=result['note'], max_seconds=min(remaining,limits['seconds_remaining']),
        fence_protocol=1,owner=runtime.process_identity(os.getpid(),request['operation_id']),
        initial_result=result,leaf_output=delivery.leaf_refs(root,request['operation_id']),
        advance_seconds=limits['advance_seconds'])
    if job is not None and job.get('configuration_revision') is not None:
        intent['configuration_revision'] = job['configuration_revision']
    from . import accepted_budget
    head = accepted_budget.read(root)
    step = job['step'] if job is not None else head.current_job['step']
    accepted_budget.accept_audit(root, step=step, operation_id=request['operation_id'],
        path=intent_path, intent=intent)
    deadline=time.clock_gettime(time.CLOCK_BOOTTIME)+intent['max_seconds']
    fresh=request
    try:
        fresh = delivery._staged(root, spec, source, request['operation_id'], Path(request['stage'])/'recovery-1', job=job, context=delivery._Deadline(deadline))
        fresh['deadline_boottime'] = deadline
        def process(phase, identity):
            _save(directory/'process.json', dict(phase=phase, identity=identity))
        result = call(fresh, process, retry=True)
    except Exception as error:
        c.write(directory/'diagnostic.json',dict(error=type(error).__name__,note=str(error)))
        preflight=not (directory/'dispatch.json').exists()
        result=dict(status='engineering_error' if preflight else 'unknown',
            note='audit_recovery_preflight_failed' if preflight else 'audit_recovery_dispatch_unknown',cleanup_confirmed=preflight)
        diagnostics, record_diagnostic = delivery._diagnostic_recorder(root, spec, dict(request, phase='audit'))
        record_diagnostic(dict(message=type(error).__name__ + ': ' + str(error),
            reference=(directory/'diagnostic.json').relative_to(root).as_posix()))
        result['diagnostic'] = diagnostics[-1]
    _save(outcome_path, dict(intent_ref=c.record_ref(intent_path),process_ref=c.record_ref(directory/'process.json') if (directory/'process.json').exists() else None, **result))
    accepted_budget.finish_audit(root,request['operation_id'])
    return result, fresh, deadline
