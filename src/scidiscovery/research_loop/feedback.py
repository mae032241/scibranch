"""Replaceable read-only progress. Never a balance, qualification or permission."""
from __future__ import annotations

import json
import math
from pathlib import Path
import stat
import subprocess

from . import contracts as c, execution, history

VERSION = 1
MAX_CALLS = 16
MAX_BYTES = 16_000


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def valid_node_soft_target(soft_target):
    fields = {'observed_tokens', 'target_tokens', 'active_seconds', 'target_seconds'}
    breakdown = {'input_tokens', 'cached_input_tokens', 'output_tokens'}
    return (isinstance(soft_target, dict)
            and set(soft_target) in (fields, fields | breakdown, fields | breakdown | {'previous_observed_tokens'})
            and all(type(soft_target[key]) is int and soft_target[key] >= 0
                    for key in breakdown | {'previous_observed_tokens'} if key in soft_target)
            and ('cached_input_tokens' not in soft_target
                 or soft_target['cached_input_tokens'] <= soft_target['input_tokens'])
            and type(soft_target['observed_tokens']) is int and soft_target['observed_tokens'] >= 0
            and type(soft_target['target_tokens']) is int and soft_target['target_tokens'] > 0
            and (soft_target['active_seconds'] is None
                 or (_finite(soft_target['active_seconds']) and soft_target['active_seconds'] >= 0))
            and _finite(soft_target['target_seconds']) and soft_target['target_seconds'] > 0)


def budget_hint(work):
    """Read only the host's fixed work/budget-status.json; unknown is never zero."""
    work = Path(work)
    path = work / 'work/budget-status.json'
    unavailable = dict(status='unavailable', observed_at=None, inflight_usage_unknown=True, review_request=None)
    try:
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
            raise history.ObserverIntegrityError('Budget feedback path is not the fixed original')
        if not path.exists():
            return unavailable
        with c.regular(path).open('rb') as stream:
            data = stream.read(4097)
    except history.ObserverIntegrityError:
        raise
    except (OSError, ValueError) as error:
        raise history.ObserverIntegrityError('Budget feedback original cannot be read') from error
    if len(data) > 4096:
        return unavailable
    try:
        value = json.loads(data.decode('utf-8'))
    except (ValueError, RecursionError):
        return unavailable
    if not isinstance(value, dict) or value.get('scope') != 'advice_only_not_authorization_or_scientific_evidence':
        return unavailable
    fields = ('updated_at_unix', 'shared_observed_tokens_remaining_upper_bound', 'shared_active_seconds_remaining',
              'current_work_observed_tokens_remaining_upper_bound', 'current_work_active_seconds_available')
    final = (value.get('current_work_boundary') == 'final_a_return'
             and value.get('final_response_allowance') == 'original_final_a_token_overrun_authorized'
             and value.get('target_kind') == 'final_a_token_target')
    token_fields = (fields[1], fields[3])
    time_fields = (fields[2], fields[4])
    unlimited_tokens = all(key in value and value[key] is None for key in token_fields)
    unlimited_time = not final and all(key in value and value[key] is None for key in time_fields)
    nullable = ((token_fields if unlimited_tokens else (fields[3],) if final else ())
                + (time_fields if unlimited_time else ()))
    if any(not (key in nullable and key in value and value[key] is None)
           and (not _finite(value.get(key)) or value[key] < 0) for key in fields):
        return unavailable
    target, reserve = value.get('target_state'), value.get('reserve_state')
    if not isinstance(target, str) or not isinstance(reserve, str) or target not in {'within', 'near', 'reached'} or reserve not in {'within', 'reached'}:
        return unavailable
    reason = 'reserve_reached' if reserve == 'reached' else 'target_' + target if target != 'within' else None
    result = dict(status='observed_advice', observed_at=value['updated_at_unix'], inflight_usage_unknown=True,
        shared_observed_tokens_remaining_upper_bound=value[fields[1]], shared_active_seconds_remaining=value[fields[2]],
        current_work_observed_tokens_remaining_upper_bound=value[fields[3]], current_work_active_seconds_available=value[fields[4]],
        target_state=target, reserve_state=reserve,
        review_request=dict(requested=bool(reason), reason=reason, enforced=False),
        scope='Last host observation only; in-flight usage and current balance are unknown. Not execution authorization.')
    if final:
        result.update(current_work_boundary=value['current_work_boundary'],
                      final_response_allowance=value['final_response_allowance'], target_kind=value['target_kind'])
    soft_target = value.get('node_soft_target')
    if valid_node_soft_target(soft_target):
        result['node_soft_target'] = dict(soft_target)
    from . import budget_notice
    result['notification_channel']=budget_notice.public_channel(value.get('notification_channel'))
    notices=budget_notice.published_notices(value)
    if notices is not None:
        keys=budget_notice.typed_notice_keys(value,notices)
        # Modern typed keys are published only for ordinary W. Each marker
        # acknowledges exactly that local notice level, never a later upgrade.
        consumed=set()
        for dimension,key in (keys or {}).items():
            try:
                if stat.S_ISREG((work/'work'/('.budget-notice-'+key)).lstat().st_mode):
                    consumed.add(dimension)
            except OSError:
                pass
        soft=(value.get('current_work_boundary')=='node_slice' and value.get('target_kind')=='soft_target'
            and not set(notices)-{'time','token'} and all(notice['cause']=='node' for notice in notices.values())
            and consumed==set(notices))
        if soft:
            result['soft_target_notice_consumed']=True
        else:
            result['closeout_notices']={dimension:(dict(cause=notice['cause'],text_consumed=True)
                if dimension in consumed else notice) for dimension,notice in notices.items()}
    elif 'closeout_notices' in value:
        result['notice_status']='unavailable'
    return result


def live(root, job):
    """Read live feedback for the exact original job."""
    root = Path(root)
    settings = c.settings(root)
    return live_from_facts(root, job, settings=settings, facts=live_facts(root, job, settings=settings))


def _unavailable(root, settings, result, error, operation):
    from . import public_output
    clean = public_output.cleaner(root, settings)
    return dict(result, public_error=dict(code=type(error).__name__,
        diagnostic=clean(f'{operation}: {type(error).__name__}: {error}', 2048)))


def live_facts(root, job, *, settings):
    """Capture the exact observer inputs while reading the current control snapshot."""
    advisory = budget_hint(c.workspace(root, job['step']))
    result = dict(version=VERSION, status='unavailable', calls=[], counts=None, omitted_count=None,
        coverage='unavailable', observed_at=None, budget=advisory,
        limitation='Budget notification capability is reported separately; advice is also available on explicit query. Unmanaged work is not covered.')
    config = settings.get('history_observer')
    chains = execution.records(root, job['step'])
    intent_path = chains[-1] / 'native-intent.json'
    if not intent_path.exists():
        return result, None
    task = c.record_ref(root / 'jobs' / f'{job["step"]:03d}.json')
    try:
        intent = c.read(c.regular(intent_path))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return _unavailable(root, settings, result, error, 'Original live-feedback intent could not be decoded'), None
    except (OSError, ValueError, RecursionError) as error:
        raise history.ObserverIntegrityError('Live feedback original intent cannot be read') from error
    if not isinstance(intent, dict) or intent.get('task_ref') != task:
        raise history.ObserverIntegrityError('Live feedback original task identity changed')
    keys = [execution.identity_from_chain(root, job['step'], chains, attempt) for attempt in range(len(chains))]
    scope = dict(step=job['step'], role=job['role'], job_ref=task,
        execution_keys=keys, mechanism_ref=None if (job.get('search') or {}).get('breadth') else ((job.get('search') or {}).get('focus') or {}).get('mechanism_ref'))
    path = chains[-1] / 'experiment-config.json'
    registered = path.exists() or config is None or config.get('contract_version') != 2
    request = dict(progress_version=VERSION, root=str(root), step=job['step'], scope=scope,
        config=config['config'] if not registered else None)
    frozen = None
    if registered:
        try:
            if not path.exists():return result, None
            frozen=c.read(c.regular(path))
            bound=frozen['scope']
            if (bound['step']!=scope['step'] or bound['role']!=scope['role'] or bound['job_ref']!=task
                    or bound['execution_key'] not in keys or bound['mechanism_ref']!=scope['mechanism_ref']):
                raise history.ObserverIntegrityError('Registered experiment observation escaped its frozen task')
        except history.ObserverIntegrityError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as error:
            return _unavailable(root, settings, result, error, 'Live execution feedback could not be observed'), None
    return result, dict(request=request, config=config, registered=registered, frozen=frozen)


def live_from_facts(root, job, *, settings, facts):
    """Run the original observer outside the ledger lock."""
    result, observer = facts
    if observer is None:
        return result
    request, config = observer['request'], observer['config']
    scope, registered = request['scope'], observer['registered']
    try:
        if registered:
            from . import experiments
            frozen = observer['frozen']
            try:
                value=dict(experiments.progress(frozen),scope=scope)
                result['review']=experiments.review_feedback(frozen)
            except experiments.IntegrityError as error:raise history.ObserverIntegrityError(str(error)) from error
        else:value = history.read_adapter(config, request)
        expected = {'version', 'scope', 'calls', 'counts', 'omitted_count', 'coverage', 'observed_at'}
        if not isinstance(value, dict) or set(value) != expected or value['version'] != VERSION:
            raise ValueError('Progress component does not support its frozen contract')
        if value['scope'] != scope:
            raise history.ObserverIntegrityError('Live feedback escaped the accepted task')
        if (not isinstance(value['calls'], list) or len(value['calls']) > MAX_CALLS
                or type(value['omitted_count']) is not int or value['omitted_count'] < 0
                or value['coverage'] not in {'complete', 'partial', 'unavailable'}
                or not _finite(value['observed_at'])):
            raise ValueError('Progress observation is not bounded')
        names = {'accepted', 'running', 'known_success', 'known_failed', 'unknown'}
        if registered:
            names |= {'submitted', 'queued', 'cancelling', 'not_submitted'}
        counts = value['counts']
        if not isinstance(counts, dict) or set(counts) != names or any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError('Progress counts require exact observed states')
        if sum(counts.values()) != len(value['calls']) + value['omitted_count']:
            raise ValueError('Progress omissions do not reconcile')
        ids = set()
        allowed = {'call_id', 'status', 'candidate_id', 'evaluation_key', 'metric', 'direction', 'wall_seconds', 'parent_candidate'}
        shapes = (allowed, allowed | {'mechanism_ref'})
        if registered:
            shapes += tuple(fields | {'returncode', 'result'} for fields in shapes)
            shapes += tuple(fields | {'native_state'} for fields in shapes)
            shapes += tuple(fields | {'public_error'} for fields in shapes)
        for row in value['calls']:
            retired = (registered and isinstance(row, dict) and set(row) == {'call_id', 'status', 'candidate_id'}
                and row['status'] == 'not_submitted' and row['candidate_id'] is None)
            if (not isinstance(row, dict) or (not retired and (set(row) not in shapes or row['status'] == 'not_submitted')) or row['status'] not in names
                    or not isinstance(row['call_id'], str) or not 0 < len(row['call_id']) <= 128 or row['call_id'] in ids):
                raise ValueError('Progress call identities are not unique')
            ids.add(row['call_id'])
            if retired:
                continue
            if 'native_state' in row and (row['native_state'] != 'cancelled' or row['status'] != 'known_failed'):
                raise ValueError('Registered cancellation observation is malformed')
            if 'result' in row and (not registered or row['returncode'] is not None and type(row['returncode']) is not int
                    or not isinstance(row['result'],dict)):
                raise ValueError('Registered result observation is malformed')
            if 'public_error' in row and not isinstance(row['public_error'],dict):
                raise ValueError('Registered public error observation is malformed')
            if 'mechanism_ref' in row:
                if not isinstance(row['mechanism_ref'],str):
                    raise history.ObserverIntegrityError('Progress mechanism identity is malformed')
                # Registered progress already consumes Records.accepted's exact
                # worker/breadth binding; only the adapter projection needs H membership.
                if not registered and row['mechanism_ref'] not in {item['mechanism_ref'] for item in (job.get('search') or {}).get('breadth',{}).get('mechanisms',[])}:
                    raise history.ObserverIntegrityError('Progress mechanism escaped frozen H combination')
            if any(row[key] is not None and (not isinstance(row[key], str) or len(row[key].encode()) > 80)
                   for key in ('candidate_id', 'evaluation_key', 'parent_candidate')):
                raise ValueError('Progress text exceeds its bound')
            if (row['direction'] not in {None, 'max', 'min'} or any(row[key] is not None and
                    not _finite(row[key]) for key in ('metric', 'wall_seconds'))):
                raise ValueError('Progress metrics require finite public observations')
        if len(history._bytes(value)) > MAX_BYTES:
            raise ValueError('Progress observation exceeds byte bound')
    except history.ObserverIntegrityError:
        raise
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
        return _unavailable(root, settings, result, error, 'Live execution feedback could not be observed')
    result.update(status='observed', **{key: value[key] for key in ('calls', 'counts', 'omitted_count', 'coverage', 'observed_at')})
    result['qualification'] = 'Completion metadata only; source/model integrity, audit and target suitability are not established.'
    return result
