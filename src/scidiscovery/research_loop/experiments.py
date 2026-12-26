"""Registered scientific execution; one owner of the original call receipts.

No model execution, domain parser, subprocess launch or Artifact service lives here.
"""
from __future__ import annotations

import argparse
import errno
from collections.abc import Mapping
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
import fcntl
import hashlib
import importlib.metadata
import inspect
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time
import traceback
from typing import Any
import uuid
from functools import wraps

from pydantic import ValidationError
from scidiscovery.artifact_agent.schema.execution import validate_relative_file_name

from . import breadth, configuration_updates
from . import instance_owner

from scidiscovery.operations.execution import (AdapterCapability, ExecutionInterfaceRegistration,
    LifecycleCapabilities, LocalFileDescriptor, MANAGED_METHODS, lifecycle_capabilities, LOCAL_RESULT_PROTOCOL,
    PENDING_EXECUTION_STATES, RETIRED_EXECUTION_PLUGINS, execution_status)
from scidiscovery.operations.runtime_plugins import (RuntimePluginContext, RuntimePluginContribution,
    HOST_EXECUTION_GATE_KEY, HOST_EXECUTION_GATE_SCHEMA, HOST_EXECUTION_GATE_CONTRACT)

GROUP = 'scidiscovery.execution_interfaces'
VERSION = 1
OBSERVATION_VERSION = 1
ADMISSION_VERSION = 1
EXPERIMENT_ADMISSION_VERSION = 2
MAX_BYTES = 256_000
MAX_ASSET = 32 * 1024 * 1024
PROBE_DEFAULT_TIMEOUT_SECONDS = 30
REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS = 60
ID = re.compile(r'[A-Za-z0-9._-]{1,128}\Z')
RETIREMENT_KEY = 'original_submission_retirement'
RETIREMENT_SCHEMA = 'scidiscovery.permanent-submission-retirement.v1'
RETIREMENT_CONTRACT = dict(version=1, identity='original_call_and_prepared_path',
    absent='permanent_not_submitted', invocation='context_manager', refunds=False)
INPUT_SOURCES_KEY = 'managed_input_sources'
INPUT_SOURCES_SCHEMA = 'scidiscovery.managed-input-sources.v1'
INPUT_SOURCES_CONTRACT = dict(version=1, view='exact_snapshot_sources',
    authoring='current_job_experiment_directory', inputs='frozen_job_originals_and_read_copies',
    scope='framework_declared_inputs_only')
_DIAGNOSTIC_REPORTER = ContextVar('execution_diagnostic_reporter',default=None)
_ADMISSION_WINDOW = ContextVar('experiment_admission_window', default=None)


class _AdmissionEnded(Exception):
    """The queue owner stopped before local preparation was published."""


@contextmanager
def admission_window(*, cancelled, cutoff):
    """Propagate the bridge lifetime without serializing host callbacks."""
    token = _ADMISSION_WINDOW.set(dict(cancelled=cancelled, cutoff=cutoff))
    try:
        yield
    finally:
        _ADMISSION_WINDOW.reset(token)


@dataclass
class SubmissionLedgerContext:
    """Host-private submission ledger context active only during bridged execution."""
    ledger: Any
    step: int
    submission_ref: str
    attempt: int
    receipts: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def bind_call(self, call_id: str) -> dict[str, Any]:
        return self.ledger.bind_call(self.step, self.submission_ref, call_id)

    def record_staged_publication(self, **kwargs: Any) -> dict[str, Any]:
        return self.ledger.record_staged_publication(self.step, self.submission_ref, **kwargs)

    def record_receipt(self, kind: str, payload: dict[str, Any]) -> None:
        self.receipts.append((kind, payload))

    def ensure_staging_dir(self) -> Path:
        return self.ledger.ensure_staging_dir()


_SUBMISSION_LEDGER_CONTEXT: ContextVar[SubmissionLedgerContext | None] = ContextVar(
    'execution_submission_ledger_context', default=None
)


@contextmanager
def submission_ledger_context(context: SubmissionLedgerContext | None):
    """Bind host-private submission ledger operations for one bridged request."""
    if context is not None and not isinstance(context, SubmissionLedgerContext):
        raise IntegrityError('Submission ledger context must be a SubmissionLedgerContext instance')
    token = _SUBMISSION_LEDGER_CONTEXT.set(context)
    try:
        yield context
    finally:
        _SUBMISSION_LEDGER_CONTEXT.reset(token)


def _file_sha256(path, *, context=None):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            if context is not None:
                context.remaining_seconds()
            block = stream.read(65536)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _publish_staged_metadata(path, raw, *, kind, result_ref, call_id=None):
    """Publish immutable metadata atomically; when bridged, commit staging proof to ledger first."""
    from . import atomic_files
    import tempfile
    ctx = _SUBMISSION_LEDGER_CONTEXT.get()
    path = Path(path)
    if ctx is None:
        atomic_files.publish_bytes(path, raw, mode=0o400)
        return
    staging_dir = ctx.ensure_staging_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix='.meta-', suffix='.staged', dir=staging_dir)
    staged_path = Path(temp_name)
    committed = False
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(raw)
            output.flush()
            os.fchmod(output.fileno(), 0o400)
            os.fsync(output.fileno())
        atomic_files._sync_directory(staging_dir)
        staged_proof = proof(staged_path)
        digest = hashlib.sha256(raw).hexdigest()
        ctx.record_staged_publication(
            call_id=call_id,
            destination_path=str(path),
            staged_path=str(staged_path),
            staged_file_identity=list(staged_proof['file_stat']),
            expected_sha256=digest,
            result_ref=result_ref,
        )
        committed = True
        os.link(staged_path, path, follow_symlinks=False)
        atomic_files._sync_directory(path.parent)
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        ctx.record_receipt(kind, result_ref)
    except BaseException:
        if not committed:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


@contextmanager
def diagnostic_reporter(reporter,*,clean):
    """Let the active bridge publish an exception acquired by its CLI owner."""
    token=_DIAGNOSTIC_REPORTER.set(dict(report=reporter,clean=clean))
    try:yield
    finally:_DIAGNOSTIC_REPORTER.reset(token)


def _report_diagnostic(error):
    reporter=_DIAGNOSTIC_REPORTER.get()
    if reporter is None:return False
    try:reporter['report'](error)
    except Exception:pass  # Troubleshooting publication cannot change call facts.
    return True


class IntegrityError(ValueError):
    pass


class UnsupportedExecution(ValueError):
    pass


class CommandOptionsError(ValueError):
    """Unsupported caller options rejected before preparation or admission."""


class ReviewRequired(ValueError):
    pass


class _AdmissionReviewRequired(ReviewRequired):
    """A control check proved this dispatch was not accepted."""


class _BudgetAdmissionUnavailable(ReviewRequired):
    """A trusted host gate refused new work; preparation may still be unresolved."""
    _REASONS = {
        'review_deadline_reached': ('budget_exhausted', 'shared_time_exhausted'),
        'reserve_reached': ('budget_exhausted', 'shared_budget_exhausted'),
        'shared_usage_unknown': ('budget_unavailable', 'shared_usage_unknown'),
    }

    def __init__(self, reason):
        self.status, self.reason = self._REASONS[reason]
        self._review_reason = reason
        super().__init__(self.reason)


class _AdmissionBudgetRefused(_BudgetAdmissionUnavailable):
    """The budget gate refused this dispatch before any external side effect."""


class _AdmissionOpportunityRequired(breadth.OpportunityRequired):
    """A control check proved this dispatch was not accepted."""


def _raise_admission_refusal(error):
    if isinstance(error, _BudgetAdmissionUnavailable):
        raise _AdmissionBudgetRefused(error._review_reason) from error
    if isinstance(error,ReviewRequired):raise _AdmissionReviewRequired(str(error)) from error
    raise _AdmissionOpportunityRequired(str(error),reason=error.reason,
        available_mechanisms=error.available_mechanisms) from error


class ConcurrentExecution(ValueError):
    pass


class LocalPreparationCleanupError(ValueError):
    """The current unsubmitted local preparation could not be removed."""


def _configuration_effect(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        first = args[0] if args else kwargs['config']
        config = first.config if isinstance(first, Records) else first
        if config.get('scope') is not None:
            from .protocol import require_scope
            require_scope(config['scope'])
        from . import contracts as c, storage_policy as storage, experiment_client
        root = experiment_client.root_for_configuration(config, allow_standalone=True)
        if root is not None:
            from . import shared_input_views
            shared_input_views.dynamic_root(root,c.workspace(root,config['scope']['step']),'retained-experiments')
        with instance_owner.lease_for_configuration(config), c.record_writer(Path(config['record_dir'])), storage.bind(root,config.get('storage_policy')):
            return function(*args, **kwargs)
    return guarded


def record_effect(function):
    @wraps(function)
    def guarded(self,*args,**kwargs):
        if self.config.get('scope') is not None:
            from .protocol import require_scope
            require_scope(self.config['scope'])
        from . import contracts as c, storage_policy as storage, experiment_client
        root = experiment_client.root_for_configuration(self.config, allow_standalone=True)
        if root is not None:
            from . import shared_input_views
            shared_input_views.dynamic_root(root,c.workspace(root,self.config['scope']['step']),'retained-experiments')
        with instance_owner.lease_for_configuration(self.config), c.record_writer(self.records.root), storage.bind(root,self.config.get('storage_policy')):
            return function(self,*args,**kwargs)
    return guarded


def _probe_eligible(config, job, intent):
    """Project probe scope from the caller's already acquired task and intent."""
    from . import budget_notice, worker_research
    if config.get('review_probe_only') is True:
        return _review_probe_eligible(config,job,intent)
    if config.get('extract_probe_only') is True:
        return _extract_probe_eligible(config,job,intent)
    return (worker_research.enabled(config) and worker_research.applicable(job)
        and job.get('project') is None and config.get('host_execution_authority') is None
        and not any(job.get(key) or intent.get(key) for key in (
            'engineering_repair','author_correction','correction_request','delivery_correction',
            'output_repair','author_closeout'))
        and budget_notice.ordinary_worker(job,intent))


def _review_probe_eligible(config, job, intent):
    from . import delivery_review
    return (job.get('role')=='A' and delivery_review.scope(job)=='delivery_review'
        and job.get('project') is None and config.get('host_execution_authority') is None
        and not any(job.get(key) or intent.get(key) for key in (
            'purpose','formal_review','final_only','final_report','engineering_repair',
            'author_correction','correction_request','delivery_correction','output_repair','author_closeout','work_repair')))


def _extract_probe_eligible(config, job, intent):
    return ((job.get('role')=='E' or (job.get('role')=='A' and job.get('purpose')=='worker_consultation'))
        and job.get('project') is None
        and config.get('host_execution_authority') is None
        and not any(job.get(key) or intent.get(key) for key in (
            'formal_review','final_only','final_report','engineering_repair','author_correction',
            'correction_request','delivery_correction','output_repair','author_closeout','work_repair')))


def _restricted_probe_client(config):
    return config.get('review_probe_only') is True or config.get('extract_probe_only') is True


def validate_probe_job_eligibility(job, accepted, scope):
    """Verify strict diagnostic probe shape and task-level eligibility."""
    from . import budget_notice, delivery_review, worker_research
    if (not isinstance(accepted, dict)
            or accepted.get('debug_probe') is not True
            or 'mechanism_binding' in accepted
            or 'result_declaration' in accepted):
        raise ValueError('Invalid diagnostic probe original')
    role = scope.get('role') if isinstance(scope, dict) else None
    if role not in {'E', 'A'} and 'extract_probe' in accepted:
        raise ValueError('Invalid diagnostic probe original')
    if role == 'W':
        if (not isinstance(job, dict)
                or job.get('role') != 'W'
                or not worker_research.applicable(job)
                or job.get('project') is not None
                or any(job.get(key) for key in (
                    'engineering_repair', 'author_correction', 'correction_request',
                    'delivery_correction', 'output_repair', 'author_closeout'))
                or not budget_notice.ordinary_worker(job, {})):
            raise ValueError('Invalid diagnostic probe original')
        worker_research.accepted_binding(accepted, scope)
    elif role == 'A':
        if isinstance(job, dict) and job.get('purpose') == 'worker_consultation':
            if (not _extract_probe_eligible({},job,{}) or accepted.get('extract_probe') is not True
                    or 'review_probe_candidate' in accepted):
                raise ValueError('Invalid diagnostic probe original')
        elif (not isinstance(job, dict)
                or job.get('role') != 'A'
                or delivery_review.scope(job) != 'delivery_review'
                or job.get('project') is not None
                or any(job.get(key) for key in (
                    'purpose', 'formal_review', 'final_only', 'final_report',
                    'engineering_repair', 'author_correction', 'correction_request',
                    'delivery_correction', 'output_repair', 'author_closeout', 'work_repair'))
                or not isinstance(accepted.get('review_probe_candidate'), dict)
                or 'extract_probe' in accepted):
            raise ValueError('Invalid diagnostic probe original')
    elif role == 'E':
        if (not isinstance(job, dict) or not _extract_probe_eligible({},job,{})
                or accepted.get('extract_probe') is not True or 'review_probe_candidate' in accepted):
            raise ValueError('Invalid diagnostic probe original')
    else:
        raise ValueError('Invalid diagnostic probe original')


def _review_probe_command(config, args):
    """A review client exposes only its narrow run and original-call reads."""
    if config.get('review_probe_only') is not True:return
    if args.command in {'capabilities','describe','lineage-status','query','lookup','collect','reconcile'}:return
    if args.command=='run' and args.probe and args.script is not None:return
    raise UnsupportedExecution('Delivery review permits only exp run --probe --script with an exact --candidate and original-call queries.')


def _extract_probe_command(config, args):
    if config.get('extract_probe_only') is not True:return
    if args.command in {'capabilities','lineage-status','query','lookup','collect','reconcile'}:return
    if args.command=='run' and args.probe and args.script is not None and args.candidate is None:return
    raise UnsupportedExecution('Extraction consultations permit only exp run --probe --script and original-call queries.')


def _review_probe_candidate(facts, reference):
    from . import accepted_prefix, originals
    if not isinstance(reference,str) or not reference:
        raise CallerError('Delivery review --probe requires an exact full frozen --candidate reference.')
    try:
        row=accepted_prefix.candidate(facts['root'],accepted_prefix.for_job(facts['job']),reference,allow_short=False)
        public=row.get('public_reference')
        if public!=reference:raise ValueError('Exact public candidate reference required')
        material=row['binding']['material']
        path=Path(originals.material_path(facts['root'],material))
        current=proof(path)
        if (not path.is_absolute() or path.resolve()!=path
                or current['size_bytes']!=material['size_bytes']):
            raise ValueError('Candidate material differs from its sealed binding')
        digest=_file_sha256(path)
        if proof(path)!=current:raise ValueError('Candidate material changed while freezing the probe')
        return dict(reference=public,path=str(path),size_bytes=current['size_bytes'],sha256=digest)
    except (OSError,ValueError,KeyError,TypeError) as error:
        raise CallerError('The --candidate reference must select one exact frozen candidate with an available sealed material binding.') from error


def _probe_options(*, parent, new, change, mechanism, code_directory, command_options, review_probe=False):
    """Validate shared probe flags before preparation or adapter effects."""
    options=dict(command_options or {})
    if (parent is not None or new or change is not None or mechanism is not None
            or code_directory is not None or 'experiment_directory' in options
            or 'result_declaration' in options):
        raise CallerError('--probe takes a single --script with optional script arguments and timeout. Omit code-directory, mechanism and result declarations.')
    default = REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS if review_probe else PROBE_DEFAULT_TIMEOUT_SECONDS
    timeout = options.setdefault('timeout_seconds', default)
    if type(timeout) is not int or timeout < 1:
        raise CallerError('--probe requires a positive integer --timeout-seconds.')
    return options


def _validate_probe_result(value):
    """Reject scientific declarations in already loaded probe metadata/results."""
    if not isinstance(value,dict):raise IntegrityError('Debug probes retain logs only')
    if (value.get('result_declaration') is not None or value.get('engineering_check') is not None
            or any(value.get(key) for key in ('outputs','declared_outputs','candidates',
                'candidate_id','candidate_ids','parent_candidate','candidate_registrations',
                'candidate_ids_omitted_count','candidates_omitted_count','outputs_omitted_count',
                'metrics_omitted_count'))
            or value.get('metric') is not None
            or 'metrics' in value and value['metrics']!=[]
            or isinstance(value.get('parent'),dict) and value['parent'].get('candidate_id') is not None):
        raise IntegrityError('Debug probes retain logs only; candidate and output declarations are forbidden')
    if value.get('result') is not None:_validate_probe_result(value['result'])


def _probe_log_original(path, directory):
    return path in {str(directory/'stdout.raw'),str(directory/'stderr.raw')}


def _require_new_execution(config, *, existing_outputs=False, debug_probe_job=None):
    """Bind active task permission and return its workspace, if managed."""
    from . import contracts as c, execution, experiment_client
    if config.get('review_probe_only') is True and debug_probe_job is None:
        raise UnsupportedExecution('Delivery review permits only an explicit CLI --probe run.')
    if config.get('extract_probe_only') is True and debug_probe_job is None:
        raise UnsupportedExecution('Extraction consultations permit only an explicit CLI --probe run.')
    root=experiment_client.root_for_configuration(config,allow_standalone=True)
    if root is None:return
    step=config['scope']['step']
    intents=list(execution.accepted_intents(root,step))
    attempt=config.get('native_attempt')
    if (not isinstance(attempt,dict) or set(attempt)!={'number','execution_key'}
            or type(attempt.get('number')) is not int or not 0<=attempt['number']<len(intents)):
        raise IntegrityError('New scientific work requires its exact accepted native attempt')
    number=attempt['number'];record,intent=intents[number]
    if attempt['execution_key']!=c.record_ref(root/'jobs'/f'{step:03d}.json' if number==0 else record/'native-intent.json'):
        raise IntegrityError('New scientific work differs from its exact accepted native intent')
    # The current bridge is bound to its own attempt. An old retained client
    # cannot lend its earlier full-task grant to the latest narrow repair.
    if intent.get('output_repair') is not None or intents[-1][1].get('output_repair') is not None:
        raise UnsupportedExecution('Output repair permits original results only; no new scientific execution or compilation')
    from . import author_closeout, worker_research
    if not existing_outputs and (author_closeout.author_intent(intent) or author_closeout.author_intent(intents[-1][1])):
        raise UnsupportedExecution('Author closeout permits completed originals only; no new scientific execution or compilation')
    if debug_probe_job is not None:
        if not _probe_eligible(config,debug_probe_job,intent):
            if config.get('extract_probe_only') is True:
                raise UnsupportedExecution('--probe requires an ordinary active E extraction or A consultation.')
            raise UnsupportedExecution('--probe requires an ordinary active W research task.')
    if worker_research.enabled(config) or existing_outputs or _restricted_probe_client(config):
        if (number!=len(intents)-1 or (record/'native-outcome.json').exists()
                or (record/'stage-end.json').exists()
                or (c.host_record(c.workspace(root,step))/'result-identity.json').exists()):
            raise UnsupportedExecution('Live W declarations require the exact active original attempt; ended work uses original-call recovery')
        if (root/'pause.request').exists():
            raise _AdmissionReviewRequired('User pause prevents new W declarations and scientific execution')
    return c.workspace(root,step)


def _review_observation(value, stamp, *, research_wall_deadline=None):
    """Interpret the same live or archived host observation without new grants."""
    reason=('host_review_observation_unavailable' if value is None else
        'review_deadline_reached' if value['deadline_boottime'] is not None and stamp['at_boottime']>=value['deadline_boottime'] else
        'host_review_observation_expired' if stamp['at_boottime']>=value['valid_until_boottime'] else
        value['reason'] if value['pending'] else None)
    result=dict(requested=bool(reason),reason=reason,
        enforced=bool(reason) and reason not in {'target_tokens_reached','target_time_reached',
            'host_review_observation_expired','host_review_observation_unavailable'},inflight_usage_unknown=True)
    if research_wall_deadline is not None:
        result['research_wall_deadline']=research_wall_deadline
    return result


def review_status(config):
    """Read host facts; an unlimited deadline still requires a finite live lease."""
    admission=config.get('admission')
    if not isinstance(admission,dict) or type(admission.get('version')) is not int or admission['version']!=ADMISSION_VERSION:
        raise UnsupportedExecution('Preserved admission contract is read-only; prepare a new instance')
    if admission.get('mode')=='hard':return dict(requested=False,reason=None,enforced=False,inflight_usage_unknown=True)
    if admission.get('mode')!='soft':raise UnsupportedExecution('Frozen review applicability is unavailable; prepare an applicable admission contract')
    from . import budget
    stamp=budget.clock_stamp()
    try:
        path=Path(admission['directory'])/'review.json'
        if path.resolve()!=path:raise IntegrityError('Host review path changed')
        path.lstat()  # Missing advice is distinct from a damaged existing original.
        value=json.loads(read(path,budget.REVIEW_MAX_BYTES))
        if (value['scope']!=config['scope'] or value['stage_anchor']!=admission['stage_anchor']
                or value['native_attempt']!=config['native_attempt'] or value['boot_id']!=stamp['boot_id']):
            raise IntegrityError('Host review facts differ from the frozen stage or native attempt')
        deadline,lease=value['deadline_boottime'],value['valid_until_boottime']
        if (deadline is not None and (type(deadline) not in (int,float) or not 0<deadline<float('inf'))
                or type(lease) not in (int,float) or not 0<lease<float('inf')):
            raise IntegrityError('Host review facts require an original deadline and finite lease')
        try:research_wall_deadline=budget.wall_deadline_policy(value.get('research_wall_deadline'))
        except ValueError:research_wall_deadline=None
        if research_wall_deadline is not None and research_wall_deadline['boot_id']!=stamp['boot_id']:
            research_wall_deadline=None
        if _restricted_probe_client(config) and deadline is not None:
            admitted=dict(boot_id=value['boot_id'],at_boottime=deadline)
            if research_wall_deadline is None or deadline<research_wall_deadline['at_boottime']:
                research_wall_deadline=admitted
        result=_review_observation(value,stamp,research_wall_deadline=research_wall_deadline)
        if 'default_timeout_seconds' in config:
            observation=value.get('research_budget_observation')
            if (isinstance(observation,dict) and set(observation)=={'eligible','deadline'}
                    and type(observation.get('eligible')) is bool):
                cutoff=observation['deadline']
                try:validated=budget.wall_deadline_policy(cutoff)
                except ValueError:validated=None
                if (cutoff is None or observation['eligible'] and validated is not None
                        and validated['boot_id']==stamp['boot_id']):
                    result['_research_budget_observation']=dict(eligible=observation['eligible'],deadline=validated)
        return result
    except FileNotFoundError:
        return _review_observation(None,stamp)
    except (KeyError,TypeError) as exc:
        raise IntegrityError('Host review facts are malformed') from exc


def review_feedback(config):
    """Optional current advice cannot erase an original operation's confirmed result."""
    try:return {key:value for key,value in review_status(config).items() if key!='_research_budget_observation'}
    except (OSError,ValueError,KeyError,TypeError):
        return dict(requested=None,reason='current_review_observation_unavailable',enforced=False,inflight_usage_unknown=True)


def _execution_budget_deadline(config,review):
    """Consume the host's exact hard-balance observation for a new W call."""
    if _restricted_probe_client(config):
        if review.get('reason') in {'host_review_observation_unavailable','host_review_observation_expired'}:
            raise _BudgetAdmissionUnavailable('shared_usage_unknown')
        return review.get('research_wall_deadline')
    if ('default_timeout_seconds' not in config or config.get('scope',{}).get('role')!='W'
            or config.get('admission',{}).get('mode')!='soft'):
        return None
    observation=review.get('_research_budget_observation')
    if observation is None:
        # Configuration publishes an initial observation synchronously. A
        # missing hard balance cannot silently grant a fresh finite interval.
        raise _BudgetAdmissionUnavailable('shared_usage_unknown')
    if not observation['eligible']:return None
    return observation['deadline']


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n').encode()


def read(path, limit=None):
    path = Path(path)
    if path.resolve() != path or not path.is_file() or limit is not None and path.stat().st_size > limit:
        raise IntegrityError('Exact bounded execution original required')
    return path.read_bytes()


def proof(path, limit=None, *, context=None):
    from . import contracts as c
    if context is not None:context.remaining_seconds()
    path=c.regular(Path(path),limit=limit)
    from scidiscovery import archive_io
    value=archive_io.stat_file(path,context=context)
    device,inode,modified,_=value['source_stat']
    value=dict(path=str(path),size_bytes=value['size_bytes'],
        file_stat=[device,inode,value['size_bytes'],modified])
    if context is not None:context.remaining_seconds()
    return value


def _matches_retained_file(current, reference):
    if current['size_bytes'] != reference['size_bytes']:
        return False
    if 'file_stat' not in reference:
        return True
    saved = reference['file_stat']
    # The kernel can renumber a mount between publishing and reading a receipt.
    return (type(saved) is list and len(saved) == 4
        and all(type(value) is int for value in saved)
        and saved[1:] == current['file_stat'][1:])


def write(path, value, *, root=None, policy=None, context=None):
    from . import atomic_files
    from . import storage_policy as storage
    path=Path(path);data=encoded(value)
    with storage.mutation(root,0 if path.exists() else len(data),policy=policy,context=context or storage.Deadline(65)):
        atomic_files.publish_bytes(path, data)


def registration(executor):
    if not isinstance(executor,str):raise ValueError('Exact registered executor key required')
    plugin, separator, binding = executor.partition(':')
    if not separator or not ID.fullmatch(plugin) or not ID.fullmatch(binding):
        raise ValueError('Exact registered executor key required')
    if plugin in RETIRED_EXECUTION_PLUGINS:
        raise UnsupportedExecution('Registered execution implementation retired')
    matches = list(importlib.metadata.entry_points().select(group=GROUP, name=plugin))
    if len(matches) != 1:
        raise UnsupportedExecution('Registered execution implementation unavailable')
    try:value = matches[0].load()
    except (ImportError,AttributeError) as exc:
        raise UnsupportedExecution('Registered execution implementation cannot be loaded') from exc
    if not isinstance(value, ExecutionInterfaceRegistration) or value.plugin_id != plugin:
        raise ValueError('Execution registration identity differs from its entry point')
    return value, binding


HOST_CONFIGURATION_FIELDS = frozenset({'scope','record_dir','native_attempt','admission','breadth',
    'engineering_repair','execution_interface','registered_implementation', 'host_execution_authority',
    'execution_host_services', 'frozen_execution_interface', 'worker_view_version', 'host_launch_implementation',
    'storage_policy','research_strategy_version','worker_research_enabled','worker_research_seed','worker_research_goal_id',
    'review_probe_only','extract_probe_only'})


def operator_configuration(value, base=None, *, initial_research_seconds=...):
    """Freeze public operator settings without constructing an adapter or fake task."""
    from scidiscovery.plugin_configuration import (PluginConfigurationError, configuration_path, read_configuration)
    if not isinstance(value,dict) or set(value) not in ({'executor','configuration'}, {'executor','config_file'}):
        raise PluginConfigurationError('plugin_config_selection_invalid', '请选择执行插件及一种配置来源。',
            field_path='executor.config.executor', hint='填写 plugin:binding 执行器及 config_file，或插件支持的内联 configuration。')
    try:
        declared, binding = registration(value['executor'])
    except (ValueError, UnsupportedExecution):
        candidate = value.get('executor')
        plugin_id = candidate.partition(':')[0] if isinstance(candidate,str) and ID.fullmatch(candidate.partition(':')[0]) else None
        raise PluginConfigurationError('plugin_executor_unavailable', '执行插件不可用或执行器标识无效。',
            field_path='executor.config.executor', hint='请检查 plugin:binding 标识并安装对应插件。', plugin_id=plugin_id) from None
    source = None
    if 'config_file' in value:
        source = configuration_path(value['config_file'], base=base, plugin_id=declared.plugin_id)
        configuration = read_configuration(source, plugin_id=declared.plugin_id)
    else:
        if declared.factory.requires_config_file:
            raise PluginConfigurationError('plugin_config_file_required', '所选执行插件要求独立配置文件。',
                hint='请填写 config_file，指向插件的 JSON 或 TOML 配置文件。', plugin_id=declared.plugin_id)
        configuration = value['configuration']
    if not isinstance(configuration,dict) or HOST_CONFIGURATION_FIELDS.intersection(configuration):
        raise PluginConfigurationError('plugin_config_fields_invalid', 'Operator execution configuration must be an object and cannot supply host identity or admission fields.',
            hint='请移除宿主身份或执行授权字段。', plugin_id=declared.plugin_id)
    if declared.factory.configure is not None:
        try:
            options = dict(binding=binding)
            if initial_research_seconds is not ...:
                # Only a provider that explicitly opts in receives preparation
                # policy. Other plugins retain their original public fields.
                try:
                    parameters = inspect.signature(declared.factory.configure).parameters
                except (ValueError, TypeError):
                    parameters = {}
                parameter = parameters.get('initial_research_seconds')
                if parameter is not None and parameter.kind in (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                    options['initial_research_seconds'] = initial_research_seconds
            configuration = declared.factory.configure(configuration, source, **options)
        except PluginConfigurationError:
            raise
        except (OSError, ValueError, TypeError):
            raise PluginConfigurationError('plugin_config_invalid', '插件配置未通过本地检查。',
                hint='请依据插件文档修正配置字段和引用文件。', plugin_id=declared.plugin_id) from None
    if not isinstance(configuration,dict) or HOST_CONFIGURATION_FIELDS.intersection(configuration):
        raise ValueError('Plugin configuration callback returned invalid operator settings')
    # Round-trip also rejects non-JSON/nonfinite settings before creating an instance.
    try:
        body=json.loads(encoded(dict(executor=value['executor'],configuration=configuration)))
    except (ValueError, TypeError):
        raise PluginConfigurationError('plugin_config_invalid', '插件配置包含不支持的值。',
            hint='请使用有限数字及可序列化的 JSON 配置值。', plugin_id=declared.plugin_id) from None
    return body


def validate_operator_configuration(value):
    if not isinstance(value,dict) or set(value) not in ({'executor','configuration'},{'executor','configuration','implementation'}):
        raise IntegrityError('Frozen operator execution configuration is malformed')
    if not isinstance(value['configuration'],dict) or HOST_CONFIGURATION_FIELDS.intersection(value['configuration']):
        raise IntegrityError('Frozen operator execution configuration is malformed')
    encoded(value)
    registration(value['executor'])
    return value


def _interface_contract(value):
    """Installed source/version metadata does not amend an execution contract."""
    return {key:item for key,item in value.items() if key not in {'code','plugin_version'}}


def _adapter(config, path, *, host_services=None):
    selected = config['execution_interface']
    declared, binding = registration(selected['executor'])
    body = {key: value for key, value in config.items() if key != 'execution_interface'}
    from . import execution_authority
    services = host_services if host_services is not None else execution_authority.host_services(config)
    contribution = declared.factory.build(RuntimePluginContext(declared.plugin_id, 'local_worker',
        Path(path), encoded(body), Path(config['record_dir']), execution_host_services=services,
        frozen_execution_interface=selected))
    if not isinstance(contribution, RuntimePluginContribution) or binding not in contribution.execution_adapters:
        raise UnsupportedExecution('Registered execution binding unavailable')
    adapter = contribution.execution_adapters[binding]
    missing = [name for name in MANAGED_METHODS if not callable(getattr(adapter, name, None))]
    if missing:
        raise UnsupportedExecution(f'Implementation does not provide the managed execution interface (missing: {", ".join(missing)})')
    if services is not None:
        gates=[item for item in adapter.capabilities() if item.key==HOST_EXECUTION_GATE_KEY]
        if (len(gates)!=1 or gates[0].schema_id!=HOST_EXECUTION_GATE_SCHEMA
                or gates[0].payload_schema_version!=1 or gates[0].kind!='execution_authority'
                or gates[0].content!=encoded(dict(HOST_EXECUTION_GATE_CONTRACT))):
            raise UnsupportedExecution('Registered implementation does not declare the trusted host execution gate')
    return declared, adapter, body


def _public_capabilities(adapter):
    from . import experiment_client
    result=[]
    for item in adapter.capabilities():
        if (not isinstance(item,AdapterCapability) or not isinstance(item.key,str) or not ID.fullmatch(item.key)
                or any(not isinstance(value,str) or not value
                       for value in (item.kind,item.schema_id,item.media_type))
                or type(item.payload_schema_version) is not int or item.payload_schema_version<=0
                or not isinstance(item.content,bytes) or not isinstance(item.public_summary,Mapping)
                or any(previous['key']==item.key for previous in result)):
            raise IntegrityError('Registered public capability contract is malformed')
        if item.key==experiment_client.FROZEN_CODE_DIRECTORY_KEY:
            expected=experiment_client.frozen_code_directory_capability()
            if item!=expected or encoded(dict(item.public_summary))!=encoded(dict(expected.public_summary)):
                raise IntegrityError('Registered code directory capability differs from its declared contract')
        if item.key==experiment_client.SAME_TURN_WAIT_KEY:
            expected=experiment_client.same_turn_wait_capability()
            if item!=expected or encoded(dict(item.public_summary))!=encoded(dict(expected.public_summary)):
                raise IntegrityError('Registered same-turn wait capability differs from its declared contract')
        result.append(dict(key=item.key,kind=item.kind,schema_id=item.schema_id,
            payload_schema_version=item.payload_schema_version,media_type=item.media_type,
            public_summary=dict(item.public_summary),size_bytes=len(item.content)))
    try:encoded(result)
    except (ValueError,TypeError) as exc:
        raise IntegrityError('Registered public capability metadata is not finite JSON') from exc
    return result


def _supports_execution_timeout(adapter):
    # Subclasses with a distinct invocation contract must opt in themselves.
    return type(adapter).__dict__.get('supports_execution_timeout') is True


def _supports_debug_probe(adapter):
    return (getattr(adapter,'supports_debug_probe',False) is True
        and _supports_execution_timeout(adapter)
        and getattr(adapter,'result_protocol',None)==LOCAL_RESULT_PROTOCOL)


def _supports_review_probe(adapter):
    return _supports_debug_probe(adapter) and getattr(adapter,'supports_review_probe',False) is True


def _supports_extract_probe(adapter):
    return _supports_debug_probe(adapter) and getattr(adapter,'supports_extract_probe',False) is True


def _worker_capabilities(adapter):
    """Producer-owned science contracts, separate from frozen host metadata."""
    method = getattr(adapter, 'worker_capabilities', None)
    items = tuple(method() if callable(method) else adapter.capabilities())
    if _supports_execution_timeout(adapter):
        from . import experiment_client
        items=(*items,experiment_client.execution_timeout_capability(adapter.config['max_seconds'],
            default_timeout_seconds=adapter.config.get('default_timeout_seconds')))
    return tuple(item for item in items if item.key not in {
        HOST_EXECUTION_GATE_KEY, RETIREMENT_KEY, INPUT_SOURCES_KEY})


def _capability_view(item):
    return dict(key=item.key, kind=item.kind, schema_id=item.schema_id,
        payload_schema_version=item.payload_schema_version, media_type=item.media_type,
        public_summary=dict(item.public_summary))


def _status_view(value):
    """Status metadata is a control object; scientific metrics retain their names."""
    result = {key: value[key] for key in ('state', 'call_id', 'candidate_id', 'evaluation_key',
        'metric', 'direction', 'wall_seconds', 'parent_candidate', 'returncode', 'result',
        'submission_disposition','public_error','timeout_seconds','terminal_reason','elapsed_seconds') if key in value}
    if isinstance(result.get('result'),dict):result['result']=_run_view(result['result'])
    return result


def _scientific_result(value):
    # These fields belong to the declared local scientific-result protocol.
    # Metric names and author-owned output labels are preserved verbatim.
    result = {key:value[key] for key in ('status','metrics','metric_sources','outputs','candidates','diagnostic',
        'metrics_omitted_count','outputs_omitted_count','diagnostics','details_ref',
        'candidates_omitted_count','diagnostics_omitted_count','detail') if key in value}
    # The optional-result parser emits fixed field diagnostics, never exception
    # text or control objects. Preserve that bounded explanation at every view.
    if value.get('status') == 'invalid' and value.get('diagnostic') in {'result_json_invalid','result_io'} and isinstance(value.get('detail'),str):
        result['detail'] = value['detail'].encode('utf-8')[:512].decode('utf-8',errors='ignore')
    return result


def _accounting_view(value):
    return {key:value[key] for key in ('state','call_id','actual','retained_dimensions') if key in value}


def _run_view(value):
    """The adapter owns its public science shape; control enforces finite JSON."""
    if not isinstance(value, dict):
        raise IntegrityError('Registered public result is not an object')
    result=json.loads(encoded(value))
    if len(encoded(result)) > MAX_BYTES:
        raise IntegrityError('Registered public result exceeds the public response bound')
    if isinstance(result.get('authorization_request'),dict):
        result['authorization_request']=dict(status='execution_decision_required')
    if isinstance(result.get('resource_accounting'),dict):
        result['resource_accounting']=_accounting_view(result['resource_accounting'])
    return result


def _recorded_public_outputs(observation, *, work, call_id):
    """Project already accepted descriptors in the owner's existing public slot."""
    if work is None:return []
    output_root=work/'work/retained-experiments'/call_id/'outputs'
    result=[]
    for item in observation.get('scientific_outputs',[]):
        descriptor=item.get('descriptor')
        name=item.get('name');size=item.get('size_bytes')
        if (not isinstance(descriptor,dict) or not isinstance(name,str)
                or descriptor.get('name')!=name or type(size) is not int or size<0
                or descriptor.get('size_bytes')!=size):continue
        relative=Path(name)
        if (not name or relative.is_absolute() or relative.as_posix()!=name
                or any(part in {'','.','..'} for part in name.split('/'))
                or '\\' in name or any(ord(char)<32 or ord(char)==127 for char in name)
                or item.get('path')!=str(output_root/relative)):continue
        result.append(dict(name=name,path=item['path'],media_type=descriptor.get('media_type'),
            size_bytes=size,retention='retained_original'))
    return result


def _registered_candidate_view(accepted, completed, outputs, *, status, registrations=None):
    """Project exact candidate identities from full owner-loaded declarations."""
    if accepted['call_id'].startswith('probe-'):return {}
    from . import generic_results
    declared=completed.get('result')
    if (generic_results.protocol(accepted['interface'])!=LOCAL_RESULT_PROTOCOL
            or status!='known_success'):return {}
    if not registrations and (not isinstance(declared,dict) or declared.get('status')!='available'
            or not isinstance(declared.get('outputs'),list) or not declared['outputs']):return {}
    row=dict(call_id=accepted['call_id'],scope=accepted['scope'],status=status,
        result_protocol=LOCAL_RESULT_PROTOCOL,execution=dict(result=declared),
        outputs=outputs,completed={},candidate_registrations=registrations or [])
    diagnostics=[]
    candidates=generic_results.candidates([row],diagnostics=diagnostics)
    # A malformed mapping is not evidence of an empty registration. The
    # original result diagnostics remain authoritative and visible as before.
    if any(item['code']=='declared_candidate_mapping_invalid' for item in diagnostics):return {}
    limit=8
    result=dict(candidate_ids=[item['id'] for item in candidates[:limit]])
    if len(candidates)>limit:result['candidate_ids_omitted_count']=len(candidates)-limit
    return result


def _frozen_registered_candidate_view(observation):
    """Only the local-result protocol owns this host registration projection."""
    from . import generic_results
    if generic_results.protocol(observation.get('interface',{}))!=LOCAL_RESULT_PROTOCOL:return {}
    public=observation.get('public_result',{})
    return {key:public[key] for key in ('candidate_ids','candidate_ids_omitted_count') if key in public}


def _requested_registration(accepted, completed, *, status):
    """Assess explicit CLI registration from full owner-loaded terminal originals."""
    from . import generic_results
    requested=(accepted.get('result_declaration') or {}).get('candidates', [])
    if not requested or status not in {'known_success','known_failed'}:
        return None
    terminal_available=completed is not None
    completed=completed or {}
    declared=completed.get('result') or {}
    row=dict(call_id=accepted['call_id'],scope=accepted['scope'],status=status,
        result_protocol=generic_results.protocol(accepted['interface']),execution=dict(result=declared),
        outputs=completed.get('outputs', []),completed={})
    projected={item['id']:item for item in generic_results.candidates([row])}
    declarations=declared.get('candidates', []) if isinstance(declared,dict) else []
    if not isinstance(declarations,list):declarations=[]
    missing = []
    conflicts = []
    observed_metrics = generic_results.observed_metrics(declared)
    for request in requested:
        matches=[item for item in declarations if isinstance(item,dict)
            and item.get('artifact')==request['artifact']]
        conflict = None
        if terminal_available:
            _, conflict = generic_results.adjudicate_candidate(matches[0] if len(matches) == 1 else None,
                request, observed_metrics=observed_metrics, merge=False)
        candidate=projected.get(generic_results.identity(row,matches[0])) if len(matches)==1 else None
        if conflict is not None:conflicts.append(conflict)
        if conflict is not None or candidate is None or 'metric' in request and candidate['metric'] is None:
            missing.append(request['artifact'])
    return dict(status='incomplete' if missing else 'complete',requested_count=len(requested),
        registered_count=len(requested)-len(missing),terminal_data='available' if terminal_available else 'unavailable',
        missing_artifacts=missing[:8],
        **(dict(conflicts=conflicts[:8]) if conflicts else {}),
        **(dict(conflicts_omitted_count=len(conflicts)-8) if len(conflicts)>8 else {}),
        **(dict(missing_artifacts_omitted_count=len(missing)-8) if len(missing)>8 else {}))


def _execution_feedback(result, *, accepted, observed, command, operation_started, work):
    """Project this operation's acquired originals without another provider read."""
    if accepted is None:return result
    from . import execution_facts
    frozen=observed if result.get('status')!='integrity_error' else None
    basis=('accepted_terminal' if frozen is not None else
        'current_observation' if command=='query' and operation_started else 'accepted_call')
    status=(frozen['status'] if frozen is not None else
        execution_status(result.get('state',result.get('status'))))
    call_id=accepted['call_id']
    if frozen is not None:
        # Only the observation producer has the complete declaration. Do not
        # reconstruct identities from a truncated public scientific preview.
        result=dict(result,**_frozen_registered_candidate_view(frozen))
    outputs=frozen.get('scientific_outputs',frozen.get('outputs',[])) if frozen is not None else None
    public_error=result.get('public_error')
    if public_error is None and frozen is not None:public_error=(frozen.get('public_result') or {}).get('public_error')
    fact=execution_facts.accepted_fact(call_id=call_id,status=status,accepted=accepted,
        observed=frozen,outputs=outputs,observation_basis=basis,
        native_state=frozen.get('native_state') if frozen is not None else result.get('state'),
        public_error=public_error)
    # A host path is never made public by dropping its prefix. Only an accepted
    # output in the existing mounted publication slot gets its declared alias.
    aliases=[]
    if work is not None and frozen is not None:
        for item in frozen.get('scientific_outputs',[]):
            # This exact existing publication slot is already mounted by the
            # native owner. Other absolute originals gain no invented alias.
            alias=Path('work/retained-experiments')/call_id/'outputs'/item['name']
            if item['path']==str(work/alias):aliases.append(alias.as_posix())
        # A fast terminal already owns a verified full observation. Reuse its
        # frozen descriptors instead of asking the provider to collect again.
        if 'outputs' not in result:
            retained=_recorded_public_outputs(frozen,work=work,call_id=call_id)
            if retained:result=dict(result,outputs=retained)
    scope=dict(kind='single_call',node='current')
    attempt=(accepted.get('native_attempt') or {}).get('number')
    if type(attempt) is int and attempt>=0:scope['attempt']=attempt
    result=dict(result,execution_facts=execution_facts.render(facts=[fact],scope=scope,
        public_refs={call_id:dict(result=aliases)},coverage='accepted_scope'))
    if result.get('status')=='collected' and frozen is not None:
        result['state']=frozen['status']
    binding=accepted.get('mechanism_binding') or {}
    if isinstance(binding.get('mechanism_ref'),str):result['mechanism_ref']=binding['mechanism_ref']
    return result


def _source_projection(config, accepted):
    """Project a declared file or its permanent code identity, without exporting code."""
    declared,_=registration(config['execution_interface']['executor'])
    return _source_projection_from_provider(config,accepted,declared.scientific_source)


def _source_projection_from_provider(config, accepted, scientific_source):
    """Use an already selected provider with the same original-source checks."""
    implementation=None;version=None;code_entry=None
    if 'code_version' in accepted:
        root=_code_version_binding(config,accepted)
        version=dict(accepted['code_version']);code_entry=_code_export_entry(root,accepted)
    if accepted.get('execution_authority') is not None:
        from . import experiment_client,contracts as c,execution_authority,execution_inputs,originals
        root=experiment_client.root_for_configuration(config)
        metadata=_source_control_metadata(config,accepted,verify_signatures=True)
        if metadata is not None and metadata['compiler'] is not None:
            subject=metadata['subject'];compiled=metadata['compiled'];compiler=metadata['compiler']
            if metadata['code_version'] is not None:
                compiler_version=metadata['code_version']
                if version is not None and version!=compiler_version:
                    raise IntegrityError('Scientific source has conflicting accepted and compiler code versions')
                version=compiler_version
            elif scientific_source is not None:
                # Legacy author-file projections keep their original scientific
                # validation. New Git metadata never takes this consumption path.
                job=c.read_job(root/'jobs'/f'{config["scope"]["step"]:03d}.json')
                binding=execution_authority.accepted_input_subject(root,job,accepted)
                if binding is not None:
                    owner=(originals.for_origin(root,subject['producer_seal']['origin_identity'])
                        if 'origin_identity' in subject['producer_seal'] else originals.node(root,subject['producer_step']))
                    compiler=execution_inputs.verify_compilation(root,compiled['compiler'],
                        material=subject['material'],client_binding=compiled.get('client_binding'),
                        **(dict(source=owner) if owner.inherited else {}))
                    author=compiler['author']
                    actual=(originals.resolve_ref(originals.source_for_ref(owner,author),author)
                        if owner.inherited else originals.resolve_root_ref(root,author))
                    implementation=dict(author,path=str(actual))
    source=(scientific_source(accepted,implementation=implementation)
        if scientific_source is not None else None)
    if (source is not None and code_entry is not None
            and {key:source.get(key) for key in ('path','size_bytes','file_stat')}==code_entry):source=None
    if source is not None and any(proof(source['path']).get(key)!=item for key,item in source.items()
            if key in {'path','size_bytes','file_stat'}):
        raise IntegrityError('Scientific source differs from its retained original')
    return source,version


def scientific_result(config, accepted, completed, observation):
    """Read the frozen public projection; legacy records gain no new meaning."""
    if 'public_result' in observation:
        return _run_view(observation['public_result'])
    result={key:completed[key] for key in ('status','native_state','returncode','wall_seconds','public_error',
        'timeout_seconds','terminal_reason','elapsed_seconds') if key in completed}
    if config['execution_interface'].get('result_protocol')==LOCAL_RESULT_PROTOCOL and isinstance(completed.get('result'),dict):
        result['result']=_scientific_result(completed['result'])
    return result


def author_file_failure(status, stderr):
    """Classify one confirmed Python file error, without interpreting science."""
    if status!='known_failed' or not isinstance(stderr,str):return None
    marker='Traceback (most recent call last):'
    if marker not in stderr:return None
    tail=stderr.rsplit(marker,1)[1].strip()
    if (not tail or not re.search(r'^ *File ".+", line [0-9]+, in .+$',tail,re.M)
            or not re.search(r'^PermissionError: \[Errno 13\] Permission denied: .+$',tail.splitlines()[-1])):
        return None
    return dict(error='PermissionError',errno='EACCES',
        diagnostic='Python PermissionError (EACCES: Permission denied) while accessing an author file')


def read_author_file_failure(status, outputs):
    """The observation owner reads only its verified public stderr tail once."""
    if status!='known_failed':return None
    logs=[item for item in outputs
        if re.fullmatch(r'execution-logs(?:-[0-9]+)?/stderr\.txt',item.get('name',''))]
    if not logs:return None
    # The built-in Local producer appends its actual logs after author outputs,
    # choosing a distinct suffix when an author used the normal log name.
    log=logs[-1];size=log['size_bytes']
    with Path(log['path']).open('rb') as stream:
        stream.seek(max(0,size-64*1024))
        text=stream.read(64*1024).decode('utf-8',errors='replace')
    failure=author_file_failure(status,text)
    return dict(failure,log_name=log['name']) if failure is not None else None


def _validate_author_file_failure(observation,accepted):
    """Consume a producer's typed diagnosis without reopening its stderr."""
    if 'author_file_error' not in observation.get('public_result',{}):return
    failure=observation['public_result']['author_file_error']
    if (not isinstance(failure,dict)
            or failure!={
                'error':'PermissionError','errno':'EACCES',
                'diagnostic':'Python PermissionError (EACCES: Permission denied) while accessing an author file',
                'log_name':failure.get('log_name'),'source_attempt':(accepted.get('native_attempt') or {}).get('number')}
            or observation['interface'].get('executor')!='local_execution:command'
            or observation.get('status')!='known_failed'
            or not isinstance(failure.get('log_name'),str)
            or re.fullmatch(r'execution-logs(?:-[0-9]+)?/stderr\.txt',failure['log_name']) is None
            or sum(item['name']==failure['log_name'] for item in observation.get('scientific_outputs',[]))!=1):
        raise IntegrityError('Author file diagnosis differs from its verified Local failure')


def _diagnostic(error, fallback, *, config=None, detail=True):
    # Keep the full exception in host diagnostics. Explicit detailed feedback
    # uses the existing public cleaner for known private paths and credentials.
    from scidiscovery.plugin_runtime.diagnostics import redact,exception_facts
    reported=_report_diagnostic(error)
    if not reported and isinstance(config,dict) and isinstance(config.get('record_dir'),str):
        try:
            from . import contracts as c
            directory=Path(config['record_dir']).parent/'execution-diagnostics'
            if directory.resolve()!=directory:raise ValueError('Diagnostic namespace changed')
            c.write(directory/(uuid.uuid4().hex+'.json'),dict(error=type(error).__name__,
                note=''.join(traceback.format_exception(error))))
        except (OSError,ValueError,TypeError):pass
    if detail and isinstance(config,dict):
        # OSError.strerror is arbitrary provider text, not the OS errno's
        # meaning. Only the latter is public; the full original was retained
        # above before any safe projection.
        message=(exception_facts(error,layer='execution',action='diagnostic',safe_only=True)['causes'][0]['message']
            if isinstance(error,OSError) else str(error))
        public=f'{fallback}: {type(error).__name__}: {message}'
        reporter=_DIAGNOSTIC_REPORTER.get()
        if reporter is not None:
            try:return redact(reporter['clean'](public,2048))
            except Exception:return redact(f'{fallback}: {type(error).__name__}; detailed diagnostic view unavailable')
        from . import public_output,experiment_client,contracts as c
        try:
            root=experiment_client.root_for_configuration(config,allow_standalone=True)
            settings=c.settings(root) if root is not None else config
            clean=public_output.cleaner(root if root is not None else Path(config['record_dir']).parent,settings)
            return redact(clean(public,2048))
        except (OSError,ValueError,KeyError,TypeError):
            return redact(f'{fallback}: {type(error).__name__}; original diagnostic retained privately; public diagnostic context unavailable')
    return redact(fallback)


def _candidate_view(config, value, *, candidate_references=None):
    """Only typed candidate choices use the host's exact readable reference map."""
    if instance_owner.configuration_root(config) is None:return value
    from . import candidate_refs, contracts as c,experiment_client
    root=experiment_client.root_for_configuration(config)
    job=c.read(c.regular(root/'jobs'/f'{config["scope"]["step"]:03d}.json'))
    references=candidate_references or {}
    def public(identity):
        return references[identity] if identity in references else candidate_refs.public_reference(root,job,identity)
    def row(item):
        result=dict(item)
        for key in ('candidate_id','parent_candidate'):
            if key in result:result[key]=public(result[key])
        if isinstance(result.get('candidate_ids'),list):
            result['candidate_ids']=[public(identity) if isinstance(identity,str) else identity
                for identity in result['candidate_ids']]
        if isinstance(result.get('parent'),dict):
            result['parent']=dict(result['parent'])
            if 'candidate_id' in result['parent']:
                result['parent']['candidate_id']=public(result['parent']['candidate_id'])
        return result
    result=row(value)
    if isinstance(result.get('calls'),list):result['calls']=[row(item) for item in result['calls']]
    return result


def _current_call_candidate_references(config, accepted, completed, *, registrations=None):
    """Map current-step local-result-v1 candidate IDs to readable scientific references."""
    if accepted is None or not isinstance(completed, dict) or instance_owner.configuration_root(config) is None:return {}
    if accepted['call_id'].startswith('probe-'):return {}
    from . import experiment_client, generic_results
    experiment_client.root_for_configuration(config)
    if generic_results.protocol(accepted.get('interface', {})) != LOCAL_RESULT_PROTOCOL:return {}
    call_id = accepted['call_id']
    step = accepted['scope']['step']
    role = accepted['scope'].get('role', 'W')
    records = Records(config)
    calls = [path.name for path in records.scientific_calls()]
    if call_id not in calls:return {}
    ordinal = calls.index(call_id) + 1
    row = dict(call_id=call_id, scope=accepted['scope'], result_protocol=LOCAL_RESULT_PROTOCOL,
        execution=dict(result=completed.get('result')), candidate_registrations=registrations or [])
    mapping = {}
    for item in generic_results.declarations(row):
        if isinstance(item, dict) and isinstance(item.get('artifact'), str):
            mapping[generic_results.identity(row, item)] = f'{role}{step:03d}-C{ordinal:03d}/{item["artifact"]}'
    return mapping


def _scientific_projection_directory(config):
    from . import contracts as c,experiment_client
    root=experiment_client.root_for_configuration(config,allow_standalone=True)
    if root is not None:
        from . import shared_input_views
        shared_input_views.dynamic_root(root,c.workspace(root,config['scope']['step']),'retained-experiments')
    record_directory=Path(config['record_dir'])
    if root is None:
        parts=record_directory.parts
        if ('host-runtime' in parts or any(parts[index:index+2]==('project','nodes') for index in range(len(parts)-1))
                or not record_directory.is_absolute() or record_directory.resolve()!=record_directory
                or not record_directory.is_dir()):
            raise IntegrityError('Scientific projection has no canonical standalone host directory')
        # Standalone Records owns this whole explicit storage namespace. Views
        # stay beside calls/ so its CAS, lock, quotas and aliases share one root.
        projection_directory=record_directory/'scientific-output-views'
    else:
        task=c.record_ref(c.regular(root/'jobs'/f'{config["scope"]["step"]:03d}.json'))
        if config['scope'].get('job_ref')!=task:
            raise IntegrityError('Scientific projection differs from its exact original task')
        projection_directory=root/'host-runtime/experiment-control'/f'{config["scope"]["step"]:03d}'/'scientific-output-views'
    if (projection_directory.resolve()!=projection_directory
            or root is not None and projection_directory.is_relative_to(record_directory)
            or projection_directory.is_relative_to(record_directory/'calls')):
        raise IntegrityError('Scientific projection must remain outside original managed calls')
    projection_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    if not projection_directory.is_dir():raise IntegrityError('Scientific projection directory is unavailable')
    return projection_directory


def _validated_scientific_outputs(selected, *, operation_context=None):
    names=set()
    for descriptor in selected:
        if not isinstance(descriptor,LocalFileDescriptor):raise IntegrityError('Scientific output descriptor is malformed')
        validate_relative_file_name(descriptor.name)
        if descriptor.name in names:
            raise IntegrityError('Scientific output requires distinct canonical names')
        names.add(descriptor.name)
        item=proof(descriptor.local_path,context=operation_context)
        if item['size_bytes']!=descriptor.size_bytes:
            raise IntegrityError('Scientific output original changed')
    return selected


def _local_original_observation(config, observation):
    """The Local producer's saved paths already name their actual originals."""
    if config['execution_interface'].get('executor')!='local_execution:command':return False
    rows=[item for name in ('proofs','outputs','scientific_outputs') for item in observation.get(name,[])]
    if observation.get('scientific_source') is not None:rows.append(observation['scientific_source'])
    if all(isinstance(item.get('path'),str) and item['path']==(item.get('source') or {}).get('path') for item in rows):
        return True
    # Existing observations have exact saved private slots. A changed new
    # descriptor must not select that compatibility branch and publish an alias.
    record_dir=config.get('record_dir') or config['execution_interface'].get('config_record',{}).get('record_dir')
    if not isinstance(record_dir,str):raise IntegrityError('Local saved observation lost its exact record directory')
    directory=Records(dict(config,record_dir=record_dir)).directory(observation['call_id'])/'observed-originals'
    if any(Path(item.get('path','')).parent!=directory
            or re.fullmatch(r'[0-9]{6}',Path(item.get('path','')).name) is None for item in rows):
        raise IntegrityError('Local observation lost its actual or saved original path')
    return False


def scientific_outputs(config, observation, *, adapter=None, include_logs=False, operation_context=None,
        accepted=None, completed=None):
    """Producer-owned science files from an already verified full observation."""
    from . import storage_policy as storage
    context=operation_context or storage.Deadline(config.get('max_seconds',65))
    storage.check(context)
    if 'scientific_outputs' in observation:
        for item in observation['scientific_outputs']:
            current=proof(item['path'],context=context)
            if any(current[key]!=item[key] for key in ('size_bytes','file_stat') if key in item):
                raise IntegrityError('Saved scientific output original changed')
        return _validated_scientific_outputs(tuple(LocalFileDescriptor.model_validate(item['descriptor']).model_copy(update={'local_path':item['path']})
            for item in observation['scientific_outputs']),operation_context=context)
    descriptors=tuple(LocalFileDescriptor.model_validate(item['descriptor']).model_copy(update={'local_path':item['path']})
        for item in observation['outputs'])
    local_protocol=config['execution_interface'].get('result_protocol')==LOCAL_RESULT_PROTOCOL
    if adapter is None:
        # Old seals remain readable but cannot acquire a newly installed domain
        # projection. The explicit built-in local protocol has a stable reader.
        if config['execution_interface'].get('result_protocol')!=LOCAL_RESULT_PROTOCOL:
            raise UnsupportedExecution('Legacy scientific projection is not frozen; retain its sealed deliverables')
        method=None
    else:
        declared,_=registration(config['execution_interface']['executor'])
        method=declared.scientific_outputs or getattr(adapter,'scientific_outputs',None)
    if accepted is not None and accepted.get('debug_probe') is True:method=None
    if callable(method):
        call=observation.get('call_id')
        if not isinstance(call,str) or not ID.fullmatch(call):raise IntegrityError('Scientific projection has no exact original call')
        projection=_scientific_projection_directory(config)/'calls'/call
        if projection.resolve()!=projection:raise IntegrityError('Scientific projection call namespace changed')
        projection.mkdir(parents=True,exist_ok=True,mode=0o700)
        options=dict(projection_directory=projection)
        try:parameters=inspect.signature(method).parameters
        except (TypeError,ValueError):parameters={}
        if 'output_directory' in parameters:
            from . import local_experiments
            options['output_directory']=local_experiments.artifact_directory(config,call)
        selected=tuple(method(descriptors,**options))
    if local_protocol:
        def original(reference):
            actual=proof(reference['path'],context=context)
            if any(actual[key]!=reference[key] for key in ('size_bytes','file_stat') if key in reference):
                raise IntegrityError('Scientific output completion original changed')
            storage.check(context)
            value=json.loads(read(Path(reference['path'])))
            storage.check(context)
            return value
        if completed is None:completed=original(observation['completed'])
        if accepted is None:accepted=original(observation['accepted'])
        status=completed.get('status')
        if config['execution_interface'].get('terminal_evidence')=='local_process':
            terminal=original(observation['native_terminal'])
            status=local_terminal_status(accepted,completed,terminal)
            if local_launch_refused(terminal):include_logs=False
        if (any(completed.get(key)!=observation.get(key) for key in ('call_id','scope','mechanism_binding'))
                or status!=observation.get('status')):
            raise IntegrityError('Scientific outputs differ from their exact completed call')
        def collected(source):
            matches=[]
            for item,descriptor in zip(observation['outputs'],descriptors):
                saved=item['source']
                if (any(saved.get(key)!=source.get(key) for key in ('path','size_bytes'))
                        or descriptor.size_bytes!=source['size_bytes']):continue
                for reference in (saved,source):
                    if 'file_stat' in reference and proof(reference['path'],context=context)['file_stat']!=reference['file_stat']:
                        raise IntegrityError('Collected scientific original changed')
                matches.append(descriptor)
            if len(matches)!=1:raise IntegrityError('Scientific output has no exact collected original')
            return matches[0]
        selected=(list(selected) if callable(method) else [collected({key:output[key]
            for key in ('path','size_bytes','file_stat') if key in output}).model_copy(
                update={'name':output['name']}) for output in completed.get('outputs',[])])
        if include_logs:
            from . import shared_originals, scientific_log_projection, experiment_client
            limits=config.get('storage_policy')
            inventory=storage.Inventory(limits,context=context)
            for item in selected:
                inventory.entry();inventory.file(item.size_bytes)
            if any(accepted.get(key)!=observation.get(key) for key in ('call_id','scope','mechanism_binding')):
                raise IntegrityError('Scientific logs differ from their exact accepted call')
            directory=Path(config['record_dir'])/'calls'/observation['call_id']
            replacements={str(directory):f'[retained execution {observation["call_id"]}]',
                str(Path(config['record_dir'])):'[retained executions]',
                accepted['script']['path']:accepted['source_script']}
            if 'entry' in accepted:
                replacements[str(directory/'inputs')]=accepted['experiment_directory']
                for item in accepted['snapshot_files']:
                    replacements[str(directory/'inputs'/item['name'])]=item['path']
                replacements[str(directory/'outputs')]=str(Path(accepted['experiment_directory'])/'artifacts')
            replacements=scientific_log_projection.encode_replacements(replacements)
            storage.check(context)
            direct=_local_original_observation(config,observation)
            references=[item for key in ('proofs','outputs','scientific_outputs') for item in observation.get(key,[])]
            if observation.get('scientific_source') is not None:references.append(observation['scientific_source'])
            direct=direct or all(item.get('path')==(item.get('source') or {}).get('path') for item in references)
            root=experiment_client.root_for_configuration(config,allow_standalone=True) or Path(config['record_dir'])
            if direct:
                from . import local_experiments
                target_directory=local_experiments.artifact_directory(config,observation['call_id'])
            else:
                target_directory=_scientific_projection_directory(config)/'local-logs'/observation['call_id']
            if target_directory.resolve()!=target_directory:
                raise IntegrityError('Scientific log projection changed its host namespace')
            target_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
            # Reserve the entire first component, including a regular file
            # or another spelling of the directory on a case-folding volume.
            occupied={item.name.split('/',1)[0].casefold() for item in selected}
            if 'log_name' in completed:
                log_name=completed['log_name']
                if (not isinstance(log_name,str) or not re.fullmatch(r'execution-logs(?:-[0-9]+)?',log_name)
                        or log_name in occupied):
                    raise IntegrityError('Invalid retained execution log directory')
            else:
                log_name='execution-logs';suffix=1
                while log_name in occupied or (direct and os.path.lexists(target_directory/log_name)
                        and (not (target_directory/log_name).is_dir() or (target_directory/log_name).is_symlink())):
                    suffix+=1;log_name=f'execution-logs-{suffix}'
            if direct:
                target_directory=target_directory/log_name
                if target_directory.is_symlink():raise IntegrityError('Scientific log directory changed')
                target_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
            for stream in ('stdout','stderr'):
                matches=[item for item in completed['proofs'] if item['path']==str(directory/(stream+'.raw'))]
                if len(matches)!=1:raise IntegrityError('Scientific log has no exact retained transport original')
                descriptor=collected(matches[0])
                def blocks():
                    return scientific_log_projection.project(descriptor.local_path,size_bytes=descriptor.size_bytes,replacements=replacements,context=context)
                inventory.entry()
                target=target_directory/(stream+'.txt')
                if target.is_symlink():raise IntegrityError('Scientific log projection must be an original file')
                if target.exists():
                    # Only an interrupted projection of these exact bytes may
                    # be reused, even if author output collection was partial.
                    from . import atomic_files
                    with atomic_files._regular_stream(target) as saved:
                        for block in blocks():
                            if saved.read(len(block))!=block:
                                raise IntegrityError('Retained scientific log differs from its original')
                        if saved.read(1):raise IntegrityError('Retained scientific log grew')
                else:
                    if direct:
                        from . import atomic_files
                        def projected_blocks():
                            for block in blocks():
                                with storage.mutation(root,len(block),policy=limits,context=context):
                                    yield block
                        atomic_files.publish_stream(target,projected_blocks(),context=context,inventory=inventory)
                    else:
                        original=shared_originals.publish_stream(root,blocks,policy=limits,context=context)
                        shared_originals.link(original,target,size_bytes=original.stat().st_size,
                            root=root,policy=limits,context=context)
                item=proof(target,context=context)
                selected.append(LocalFileDescriptor(name=log_name+'/'+stream+'.txt',local_path=str(target),
                    size_bytes=item['size_bytes'],media_type='text/plain'))
        selected=tuple(selected)
    elif not callable(method):selected=descriptors
    return _validated_scientific_outputs(selected,operation_context=context)


def _collected_view(config, call_id, observation, adapter, *, operation_context=None):
    """Give retained scientific outputs stable names without object-store addresses."""
    from . import contracts as c,experiment_client
    root=experiment_client.root_for_configuration(config)
    work=c.workspace(root,config['scope']['step'])
    from . import shared_input_views
    shared_input_views.dynamic_root(root,work,'retained-experiments')
    result = []
    from . import storage_policy as storage
    context=operation_context or storage.Deadline(config['max_seconds'])
    inventory=storage.Inventory(config.get('storage_policy'),context=context)
    directory=Records(config).directory(call_id)
    if (observation.get('call_id')!=call_id
            or observation['accepted']['path']!=str(directory/'accepted.json')
            or observation['completed']['path']!=str(directory/'completed.json')):
        raise IntegrityError('Collected scientific output lost its exact call controls')
    verify_observation(observation,lambda item:Path(item['path']),
        interface=config['execution_interface'],context=context,verify_files=False)
    accepted=json.loads(read(directory/'accepted.json'));completed=json.loads(read(directory/'completed.json'))
    direct=_local_original_observation(config,observation)
    output_root=shared_input_views.dynamic_root(root,work,'retained-experiments')/call_id/'outputs'
    for descriptor in scientific_outputs(config,observation,adapter=adapter,include_logs=True,operation_context=context,
            accepted=accepted,completed=completed):
        inventory.entry();inventory.file(descriptor.size_bytes)
        target=output_root/descriptor.name
        if direct:
            if Path(descriptor.local_path)!=target or target.resolve()!=target:
                raise IntegrityError('Local scientific output is outside its declared actual public original')
        else:
            actual=Path(descriptor.local_path)
            if actual.resolve()!=actual:raise IntegrityError('Collected scientific output original changed')
            public_run=False
            model=completed.get('model');run_id=completed.get('run_id');runs=accepted.get('runs_root')
            if (isinstance(model,dict) and isinstance(runs,str) and type(run_id) is int and run_id>0
                    and actual==Path(model['path'])==Path(runs)/f'model_run{run_id}.pkl'):
                public=Path(runs)
                row=json.loads(read(directory/'row.json'))
                saved=proof(actual,context=context)
                if (not public.is_absolute() or public.resolve()!=public or not public.is_relative_to(root)
                        or type(run_id) is not int or run_id<1
                        or actual!=public/f'model_run{run_id}.pkl' or completed['status']!='known_success'
                        or row.get('run_id')!=run_id or row.get('model_path')!=str(actual)
                        or row.get('script')!=accepted['source_script'] or row.get('ok') is not True
                        or any(saved[key]!=model[key] for key in ('size_bytes','file_stat') if key in model)):
                    raise IntegrityError('Collected public run model differs from its exact receipt call')
                public_run=True
            if actual.is_relative_to(output_root) or public_run:
                target=actual
            else:
                raise UnsupportedExecution('Scientific output has no readable original in its exact call public output directory')
        result.append(dict(name=descriptor.name,path=str(target),media_type=descriptor.media_type,
            size_bytes=descriptor.size_bytes,retention='retained_original'))
    return dict(status='collected', call_id=call_id, outputs=result,
        **_frozen_registered_candidate_view(observation))


def freeze(config, executor, *, path=None, worker_options=None):
    """Host preparation only: freeze selected executor, configuration and flags."""
    from .protocol import require_scope
    require_scope(config.get('scope'))
    value = dict(config)
    from . import storage_policy as storage
    value['storage_policy'] = storage.configuration(value.get('storage_policy'))
    from . import breadth
    breadth.validate(value.get('breadth'))
    value.setdefault('admission',dict(version=ADMISSION_VERSION,mode='unavailable'))
    scope=value.get('scope')
    if (not isinstance(scope,dict) or set(scope)!={'step','role','job_ref','execution_key','mechanism_ref','handoff_protocol'}
            or type(scope.get('step')) is not int or scope['step']<=0 or scope['role'] not in {'H','W','A','E'}
            or not isinstance(scope.get('job_ref'),dict) or set(scope['job_ref'])!={'path'}
            or not isinstance(scope.get('execution_key'),dict) or set(scope['execution_key'])!={'path'}):
        raise IntegrityError('Exact host-bound scientific execution scope required')
    value.setdefault('max_seconds',65)
    if type(value['max_seconds']) not in (int,float) or not 0<value['max_seconds']<float('inf'):
        raise ValueError('Finite frozen execution time limit required')
    value['execution_interface'] = dict(executor=executor)
    declared, adapter, body = _adapter(value, path or Path(config['record_dir']).parent / 'config.json')
    if worker_options is not None:
        worker_options.pop('debug_probe',None)
        worker_options.pop('review_probe',None)
        worker_options.pop('extract_probe',None)
    if worker_options is not None and _supports_execution_timeout(adapter):
        worker_options['max_seconds']=value['max_seconds']
        if 'default_timeout_seconds' in value:
            worker_options['default_timeout_seconds']=value['default_timeout_seconds']
        if _supports_debug_probe(adapter):
            worker_options['debug_probe']=True
        if value.get('review_probe_only') is True and _supports_review_probe(adapter):
            worker_options['review_probe']=True
    if worker_options is not None and value.get('extract_probe_only') is True and _supports_extract_probe(adapter):
        worker_options['extract_probe']=True
    result_protocol=getattr(adapter,'result_protocol',None)
    if result_protocol is not None and (not isinstance(result_protocol,str) or not 0<len(result_protocol.encode())<=160):
        raise ValueError('An execution result protocol requires an explicit bounded identifier')
    if declared.projection_contract is not None and (not isinstance(declared.projection_contract,str)
            or not 0<len(declared.projection_contract.encode())<=160):
        raise ValueError('Execution projection requires an explicit bounded contract identifier')
    value['execution_interface'] = dict(version=VERSION, executor=executor, plugin_version=declared.version,
        observation_version=OBSERVATION_VERSION,
        **(dict(projection_contract=declared.projection_contract) if declared.projection_contract is not None else {}),
        terminal_evidence=getattr(adapter,'terminal_evidence_kind','adapter_result'),
        result_protocol=result_protocol,
        config_record=body,
        capabilities=asdict(lifecycle_capabilities(adapter)))
    if 'registered_implementation' in value or adapter.capabilities():
        value['execution_interface']['public_capabilities']=_public_capabilities(adapter)
    return value


@instance_owner.effect
def configure(root,step,executor,config,output,*,worker_options=None):
    """Freeze a host-bound interface before the Worker enters its existing namespace."""
    from .protocol import require_current
    require_current(root)
    from . import contracts as _contracts
    require_current(root,_contracts.read(_contracts.regular(Path(root)/'jobs'/f'{step:03d}.json')))
    from . import contracts as c, execution, budget
    root=Path(root).resolve()
    material_sources = {}
    job=c.read_job(root/'jobs'/f'{step:03d}.json', sources=material_sources)
    c._validate_inputs(root,c.workspace(root,step),job,_sources=material_sources)
    record=execution.record(root,step)
    intent=c.read(c.regular(record/'native-intent.json'))
    attempt_number=len(execution.records(root,step))-1
    if job['role'] in {'A','E'}:
        intents=list(execution.accepted_intents(root,step))
        record,intent=intents[-1]
        attempt_number=len(intents)-1
    if intent.get('task_ref')!=c.record_ref(root/'jobs'/f'{step:03d}.json'):
        raise IntegrityError('Host configuration has no exact accepted scientific task')
    native_attempt=dict(number=attempt_number,execution_key=execution.identity(root,step))
    selected=configuration_updates.for_job(root, job).get('execution_config')
    implementation={}
    if selected is not None:
        expected=dict(selected['configuration'])
        if executor=='local_execution:command':
            expected.setdefault('cwd',job['project']['base_root'] if job.get('project') is not None
                else str(c.workspace(root,step)))
        if executor!=selected['executor'] or config!=selected['configuration']:
            raise IntegrityError('Host execution configuration differs from the frozen operator selection')
        config=expected
        if 'implementation' in selected:implementation=dict(registered_implementation=selected['implementation'])
    elif isinstance(config,dict) and set(config)=={'config_file'}:
        config=operator_configuration(dict(executor=executor,config_file=config['config_file']))['configuration']
    # Other mappings are trusted launcher settings, which may already contain
    # host bindings. Rebind them to this accepted task below; operator settings
    # are checked separately before preparation or explicit file selection.
    admission=budget.review_configuration(root,job)
    from .protocol import stage_scope
    from . import candidate_refs, experiment_client
    value=dict(config,**implementation,record_dir=str(experiment_client.record_directory(root,step)),native_attempt=native_attempt,admission=admission,
        scope=stage_scope(root,job),breadth=(job.get('search') or {}).get('breadth'),
        **(dict(engineering_repair=dict(candidate_id=candidate_refs.resolve_reference(root,job,
            job['engineering_repair']['candidate_id']))) if job.get('engineering_repair') else {}))
    if worker_options is not None:
        worker_options.pop('review_probe',None)
        worker_options.pop('extract_probe',None)
    if job['role'] in {'A','E'}:
        use_extract = job['role']=='E' or job.get('purpose')=='worker_consultation'
        eligible = _extract_probe_eligible if use_extract else _review_probe_eligible
        if (not eligible(value,job,intent) or (record/'native-outcome.json').exists()
                or (record/'stage-end.json').exists()
                or (c.host_record(c.workspace(root,step))/'result-identity.json').exists()):return None
        value['extract_probe_only' if use_extract else 'review_probe_only']=True
    task_settings=c.settings(root,job)
    value['storage_policy'] = task_settings.get('storage_policy')
    from . import worker_research
    if worker_research.applicable(job):
        value['worker_research_enabled'] = True
        value['worker_research_goal_id']=task_settings['goal_id']
        value['worker_research_seed']=list((job.get('search') or {}).get('worker_research',{}).get('seed',[]))
    client = None
    value['worker_view_version'] = 1
    original=record/'experiment-config.json'
    if original.exists():
        retained=c.read(c.regular(original))
        if 'host_launch_implementation' in retained:value['host_launch_implementation']=retained['host_launch_implementation']
    if Path(output).absolute().parent==c.workspace(root,step)/'work':
        if experiment_client.location(output) != (root, step):
            raise IntegrityError('Execution client differs from its canonical task workspace')
        client = experiment_client.stub(job, native_attempt['number'])
        if Path(output).exists():
            old=c.read(c.regular(Path(output)))
            if (not isinstance(old,dict) or set(old)!=set(client)
                    or old.get('step')!=step or old.get('worker_view_version')!=1):
                raise IntegrityError('Frozen execution client changed')
    if configuration_updates.for_job(root, job).get('execution_resource_policy') is not None and job['role'] == 'W':
        from . import execution_authority
        value['host_execution_authority'] = execution_authority.contract(root, job)
    produced_options=worker_options if worker_options is not None else {}
    value=freeze(value,executor,path=output,worker_options=produced_options)
    if value.get('review_probe_only') is True:
        if produced_options.get('review_probe') is not True:
            if worker_options is not None:worker_options.pop('debug_probe',None)
            return None
    if value.get('extract_probe_only') is True and produced_options.get('extract_probe') is not True:
        if worker_options is not None:worker_options.pop('debug_probe',None)
        return None
    if worker_options is not None and not _probe_eligible(value,job,intent):
        worker_options.pop('debug_probe',None)
    updates=[]
    # Complete originals remain in the existing host-control namespace.
    projection=root/'host-runtime/experiment-control'/f'{value["scope"]["step"]:03d}'/'interfaces'/f'{native_attempt["number"]:03d}.json'
    for path in ((record/'experiment-config.json',projection) if client is not None else (Path(output),record/'experiment-config.json',projection)):
        if path.exists():
            old=c.read(c.regular(path))
            if (old==value or
                    {key:item for key,item in old.items() if key!='execution_interface'}==
                    {key:item for key,item in value.items() if key!='execution_interface'}
                    and _interface_contract(old['execution_interface'])==_interface_contract(value['execution_interface'])):
                value=old
                continue
            if path in (record/'experiment-config.json',projection) or old.get('scope')!=value['scope']:
                raise IntegrityError('Frozen experiment configuration changed')
        updates.append(path)
    # Validate every immutable conflict before replacing the current pointer.
    for path in updates:
        c.write(path,value);path.chmod(0o400)
    if client is not None:
        output=Path(output)
        c.write(experiment_client.binding_path(root,job,output),
            dict(client=client,configuration=proof(record/'experiment-config.json')))
        c.write(output,client);output.chmod(0o400)
    return value


def load(config, *, path=None, host_services=None):
    from .protocol import require_scope
    require_scope(config.get('scope') if isinstance(config,dict) else None)
    if not isinstance(config,dict):
        raise IntegrityError('Frozen execution configuration is malformed')
    if 'admission' not in config:
        raise UnsupportedExecution('Preserved admission contract is read-only; prepare a new instance')
    selected = config.get('execution_interface')
    if not isinstance(selected, dict) or type(selected.get('version')) is not int or selected['version'] != VERSION:
        raise UnsupportedExecution('Preserved execution configuration is read-only; prepare a new registered instance')
    if config.get('host_execution_authority') is not None:
        from . import execution_authority
        execution_authority.host_services(config)
    current=freeze({key: value for key, value in config.items() if key != 'execution_interface'}, selected['executor'], path=path)
    if ({key:value for key,value in current.items() if key!='execution_interface'} !=
            {key:value for key,value in config.items() if key!='execution_interface'}
            or _interface_contract(current['execution_interface']) != _interface_contract(selected)):
        raise IntegrityError('Frozen execution contract or configuration changed')
    _, adapter, _ = _adapter(config, path or Path(config['record_dir']).parent / 'config.json',host_services=host_services)
    return adapter


def original_configuration(config,call_id):
    """Resolve one accepted call's exact configuration, never the latest attempt."""
    accepted=Records(config).accepted(call_id)
    if (accepted.get('native_attempt')==config.get('native_attempt')
            and accepted.get('interface')==config['execution_interface']):
        return config
    attempt=accepted.get('native_attempt')
    if (not isinstance(attempt,dict) or set(attempt)!={'number','execution_key'}
            or type(attempt.get('number')) is not int or not 0<=attempt['number']<10000):
        raise IntegrityError('Original execution native attempt is unavailable')
    from . import experiment_client, execution, contracts as c
    root=experiment_client.root_for_configuration(config)
    step=config['scope']['step']
    intents=list(execution.accepted_intents(root,step))
    number=attempt['number']
    if (number>=len(intents) or attempt['execution_key']!=c.record_ref(
            root/'jobs'/f'{step:03d}.json' if number==0 else intents[number][0]/'native-intent.json')):
        raise IntegrityError('Original execution native attempt differs from its exact accepted intent')
    path=root/'host-runtime/experiment-control'/f'{config["scope"]["step"]:03d}'/'interfaces'/f'{attempt["number"]:03d}.json'
    original=json.loads(read(path))
    if (original.get('scope')!=config['scope'] or original.get('record_dir')!=config['record_dir']
            or original.get('native_attempt')!=attempt or original.get('execution_interface')!=accepted.get('interface')):
        raise IntegrityError('Original execution configuration differs from accepted binding')
    return original


def original_adapter(config,call_id,capability):
    """Both the current permission and the original interface must allow an action."""
    if config.get('review_probe_only') is True and capability not in {'query','lookup_submission','collect'}:
        raise UnsupportedExecution('Delivery review permits only original-call queries and reconciliation.')
    if config.get('extract_probe_only') is True and capability not in {'query','lookup_submission','collect'}:
        raise UnsupportedExecution('Extraction consultations permit only original-call queries and reconciliation.')
    current=load(config)
    def allowed(settings,adapter):
        if capability=='retire':
            _retirement_capability(settings['execution_interface'])
            return callable(getattr(adapter,'retire_original',None))
        return getattr(lifecycle_capabilities(adapter),capability)
    if not allowed(config,current):
        raise UnsupportedExecution('Requested original execution operation unavailable')
    original=original_configuration(config,call_id)
    adapter=current if original is config else load(original)
    if not allowed(original,adapter):
        raise UnsupportedExecution('Original execution operation unavailable')
    return original,adapter


def _direct_execution_input(config, metadata, prepared, original, *, client_facts):
    """Use the accepted code or exact original-package binding, without copying it."""
    if 'code_version' in metadata:return True
    if config.get('worker_view_version')!=1:return False
    tcad=metadata.get('tcad')
    if isinstance(tcad,dict) and 'prepared' in tcad:
        bound=tcad['prepared']
        if (not isinstance(bound,dict)
                or set(bound) not in (set(prepared),set(prepared)|{'file_stat'})):
            raise IntegrityError('Prepared execution binding fields differ')
        if 'file_stat' in bound:
            saved=bound['file_stat']
            if (not isinstance(saved,list) or len(saved)!=4
                    or any(type(value) is not int for value in saved)
                    or saved[2]!=prepared['size_bytes'] or saved!=original.get('file_stat')):
                raise IntegrityError('Prepared execution input original changed')
        if {key:value for key,value in bound.items() if key!='file_stat'}!=prepared:
            raise IntegrityError('Prepared execution binding differs')
        return True
    if (isinstance(metadata.get('source_script'),str)
            and Path(metadata['source_script']).absolute()!=Path(prepared['local_path'])):
        from . import experiment_client
        selected=experiment_client._observe_payload_path(config,metadata['source_script'],facts=client_facts)
        return (selected==Path(prepared['local_path'])
            and selected!=Path(metadata['source_script']).absolute())
    return False


class Records:
    """One canonical accepted/process/terminal/completed owner, shared by drivers."""
    def __init__(self, config):
        self.config = config
        self.root = Path(config['record_dir'])
        self._preparation_node_held = False
        self._research_prior_calls = None
        self._research_state = None
        self._pending_declaration = None
        if self.root.resolve() != self.root:
            raise IntegrityError('Execution record namespace changed')

    def storage_root(self):
        from . import experiment_client
        return experiment_client.root_for_configuration(self.config,allow_standalone=True) or self.root

    def live_status(self, call_id, state, *, accepted=None, public_result=None):
        # Optional presentation must never change a durable call's outcome.
        try:self._live_status(call_id,state,accepted=accepted,public_result=public_result)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError,RecursionError):pass

    def research_status(self, state):
        # The declaration writer already loaded this exact state under admission.
        self._research_state=state
        try:self._live_status(None,None)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError,RecursionError):pass

    def _live_status(self, call_id, state, *, accepted=None, public_result=None):
        """Publish bounded display facts inside the receipt owner's transaction.

        This replaceable projection is never admission or scientific evidence.
        Missing legacy entries remain unknown; no receipt tree is reconstructed.
        """
        states={'accepted','submitted','queued','running','cancelling','known_success',
            'known_failed','not_submitted','unknown'}
        if call_id is not None and (not isinstance(call_id,str) or not ID.fullmatch(call_id)):
            raise IntegrityError('Execution display identity is invalid')
        state='unknown' if call_id is None else state if state in states else execution_status(state)
        if state not in states:state='unknown'
        path=self.root/'live-status.json'
        try:
            previous=json.loads(read(path,65536))
            if (not isinstance(previous,dict) or previous.get('version')!=1 or previous.get('scope')!=self.config['scope']
                    or not isinstance(previous.get('calls'),dict) or len(previous['calls'])>128):
                previous={}
        except (OSError,ValueError,TypeError,RecursionError):previous={}
        calls=dict(previous.get('calls') or {})
        partial=previous.get('partial',True)
        # The first writer knows whether it is publishing the first accepted
        # call only from its admission's existing inventory, never a new scan.
        if accepted is not None and accepted.get('_display_first_call') is True:partial=False
        if call_id is None:pass
        elif call_id in calls or len(calls)<128:
            prior=calls.get(call_id) or {}
            attempt=((accepted or {}).get('native_attempt') or {}).get('number',prior.get('attempt'))
            if type(attempt) is not int or attempt<0:attempt=None;partial=True
            def mapping(value):return value if isinstance(value,dict) else {}
            display=dict(mapping(prior.get('display')))
            from .worker_research import public_text as text
            if accepted is not None:
                entry=mapping(accepted.get('code_version')).get('entry')
                if (not isinstance(entry,str) or not entry or entry.startswith(('/','\\'))
                        or '\\' in entry or '..' in entry.split('/')
                        or re.match(r'^[A-Za-z]:',entry)):
                    source=accepted.get('source_script')
                    entry=source.replace('\\','/').rsplit('/',1)[-1] if isinstance(source,str) else None
                display['entry']=text(entry,160)
                binding=mapping(accepted.get('mechanism_binding'))
                research=mapping(binding.get('research_binding'))
                purpose=mapping(research.get('experiment_question'))
                display['purpose']=text(purpose.get('question') if research else accepted.get('change_intent'),240)
                if research:
                    from .worker_research import public_mechanism
                    snapshot=public_mechanism(research)
                    if snapshot is not None:
                        display['research_binding']=snapshot
                        display['mechanism']=snapshot['label']
                    display['change_criterion']=text(purpose.get('change_criterion'),240)
                else:
                    mechanism=binding.get('mechanism_ref')
                    declarations=mapping(self.config.get('breadth')).get('mechanisms') or []
                    if not isinstance(declarations,list):declarations=[]
                    declaration=next((row for row in declarations if isinstance(row,dict)
                        and row.get('mechanism_ref')==mechanism),{}) if mechanism is not None else {}
                    display['mechanism']=text(declaration.get('label'),160)
            if public_result is not None:
                result=mapping(mapping(public_result).get('result'))
                display['result_status']=result.get('status') if isinstance(result.get('status'),str) and result.get('status') in {
                    'available','missing','invalid','unavailable'} else 'unavailable'
                metrics=[];declared=result.get('metrics') or []
                if not isinstance(declared,list):declared=[]
                metric_sources=result.get('metric_sources')
                static_names={item['name'] for item in metric_sources
                    if isinstance(item,dict) and isinstance(item.get('name'),str)
                    and item.get('source')=='cli_declared'} if isinstance(metric_sources,list) else set()
                for metric in declared[:3]:
                    if not isinstance(metric,dict):continue
                    name=text(metric.get('name'),80);number=metric.get('value')
                    if (name is None or type(number) not in (int,float)
                            or not -float('inf')<number<float('inf') or len(str(number))>32):continue
                    shown=dict(name=name,value=number,unit=text(metric.get('unit'),40))
                    if metric.get('name') in static_names:shown['source']='cli_declared'
                    metrics.append(shown)
                display['metrics']=metrics
                display['metrics_partial']=len(metrics)<len(declared) or bool(result.get('metrics_omitted_count'))
            calls[call_id]=dict(state=state,attempt=attempt,updated_at=time.time())
            if display:calls[call_id]['display']=display
            if (prior.get('state') in {'known_success','known_failed','not_submitted'}
                    and state not in {'known_success','known_failed','not_submitted'}):
                calls[call_id]=prior
        else:partial=True
        value=dict(version=1,scope=self.config['scope'],calls=calls,partial=bool(partial),
            updated_at=time.time(),source='execution_receipt_owner')
        from . import worker_research
        if worker_research.enabled(self.config):
            if self._research_state is not None:
                value['research']=worker_research.project(self._research_state)
            elif isinstance(previous.get('research'),dict):value['research']=previous['research']
            if accepted is not None and self._research_prior_calls is not None:
                value['research_investment']=worker_research.investment(self.config['scope'],
                    [*self._research_prior_calls,accepted],research_state=self._research_state)
            elif previous.get('research_investment') is not None:
                value['research_investment']=previous['research_investment']
        if accepted is not None and accepted.get('_display_same_submit') is True:
            prior_call=(previous.get('calls') or {}).get(call_id)
            if (isinstance(prior_call,dict) and call_id in calls
                    and all(type(stamp) in (int,float) and 0<=stamp<=2**53-1
                        for stamp in (previous.get('updated_at'),prior_call.get('updated_at')))):
                # The adapter already displayed this submission. Ignore only
                # this binding's timestamps; preserve every other projected fact.
                comparison_calls=dict(calls)
                comparison_calls[call_id]=dict(calls[call_id],updated_at=prior_call['updated_at'])
                if dict(value,calls=comparison_calls,updated_at=previous['updated_at'])==previous:return
        data=encoded(value)
        # Preserve execution counts when optional descriptions exceed the slot.
        # Only this compact display is bounded; originals remain unchanged.
        for row in sorted(calls.values(),key=lambda row:row.get('updated_at',0)):
            if len(data)<=65536:break
            row.pop('display',None)
            data=encoded(value)
        if len(data)>65536:raise ValueError('Execution display exceeds its fixed bound')
        if path.resolve()!=path or path.is_symlink() or path.exists() and not path.is_file():
            raise IntegrityError('Execution display is not an ordinary mutable slot')
        from . import atomic_files,storage_policy as storage
        with storage.mutation(None,0 if path.exists() else len(data),context=storage.Deadline(65)):
            atomic_files.replace_ephemeral_bytes(path,data)

    def calls(self):
        root = self.root / 'calls'
        if root.resolve() != root:
            raise IntegrityError('Execution call namespace changed')
        paths = sorted(root.iterdir()) if root.exists() else []
        if any(path.resolve() != path or not path.is_dir() for path in paths
                if not path.name.startswith('probe-')):
            raise IntegrityError('Execution call directory changed')
        return paths

    def scientific_calls(self):
        return partition_calls(self)[0]

    def probe_calls(self):
        return partition_calls(self)[1]

    def directory(self, call_id):
        if not isinstance(call_id, str) or not ID.fullmatch(call_id):
            raise ValueError('Exact original execution identity required')
        path = self.root / 'calls' / call_id
        if path.resolve() != path or not path.is_dir():
            raise IntegrityError('Original execution call unavailable')
        return path

    @contextmanager
    def lease(self, name='node.lock', *, context=None):
        if name=='accept.lock' and self.config.get('admission',{}).get('mode')=='soft':
            path=Path(self.config['admission']['directory'])/'accept.lock'
            fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW)
            try:
                if context is None:fcntl.flock(fd,fcntl.LOCK_EX)
                else:
                    while True:
                        context.remaining_seconds()
                        try:
                            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
                        except BlockingIOError:time.sleep(min(.05,context.remaining_seconds()))
                yield
            finally:os.close(fd)
            return
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / name, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def _preparation_lease(self):
        """One dispatch owns the existing node lock through preparation."""
        with self.lease():
            self._preparation_node_held = True
            try:yield
            finally:
                self._pending_declaration = None
                self._preparation_node_held = False

    @contextmanager
    def admission_lease(self, *, context=None):
        """Use the same short lock order for preflight and durable acceptance."""
        with ExitStack() as locks:
            try:
                if not self._preparation_node_held:locks.enter_context(self.lease())
                locks.enter_context(self.lease('accept.lock',context=context))
            except BlockingIOError as error:
                raise ConcurrentExecution('Another admission still owns its lease; no new call was accepted') from error
            yield

    def admission_binding(self, mechanism, *, expected_calls=None, recovery_admission=None, recovery_binding=None, preflight_binding=None, _research_publish=False, review_facts=None, debug_probe=False):
        calls=self.calls()
        if expected_calls is not None and [path.name for path in calls]!=expected_calls:
            raise ConcurrentExecution('Another original execution was accepted; query its identity')
        if recovery_admission is None:
            review=review_status(self.config)
            if review_facts is not None:review_facts.update(review)
            if review['requested'] and review['enforced']:
                reason=review['reason']
                if reason in _BudgetAdmissionUnavailable._REASONS:
                    raise _BudgetAdmissionUnavailable(reason)
                raise ReviewRequired(reason)
            _execution_budget_deadline(self.config,review)
        else:
            recovery_admission()
        if debug_probe:
            from . import delivery_review
            # The record directory belongs to this review node across its native attempts.
            if (self.config.get('review_probe_only') is True and delivery_review.MAX_PROBE_CALLS is not None
                    and sum(path.name.startswith('probe-') for path in calls)>=delivery_review.MAX_PROBE_CALLS):
                raise ReviewRequired(f'Delivery review permits at most {delivery_review.MAX_PROBE_CALLS} accepted --probe calls per node')
            return None
        from . import worker_research
        if worker_research.enabled(self.config):
            # The admission owner observes each exact original once; native
            # polling consumes only its compact derived view.
            try:
                self._research_prior_calls=[self._accepted_document(path) for path in calls
                    if not path.name.startswith('probe-')]
            except (json.JSONDecodeError,UnicodeDecodeError) as error:
                raise IntegrityError('Accepted execution binding is malformed') from error
            for accepted in self._research_prior_calls:worker_research.call_fact(accepted,self.config['scope'])
            if recovery_admission is not None:
                # Explicit host recovery owns its original allocation proof;
                # current declarations cannot redefine that original call.
                if preflight_binding is not None:raise ValueError('Recovery cannot replace its original allocation binding')
                return worker_research.check_binding(recovery_binding,self.config['scope'])
            if preflight_binding is not None:
                # The dispatch still owns node.lock and the same Records
                # instance as preflight. Consume its prepared snapshot once;
                # replaying dependent merge/revise actions can create a new
                # revision after external preparation has already happened.
                if not self._preparation_node_held or self._research_state is None:
                    raise ValueError('Worker declaration requires its original dispatch preflight')
                binding=worker_research.check_binding(preflight_binding,self.config['scope'])
                state=worker_research.validate_state(self._research_state,self.config['scope'])
                row=worker_research.declaration_snapshot(binding,state['mechanisms'].get(binding['mechanism_ref']))
                if state['mechanisms'].get(binding['mechanism_ref'])!=row:
                    raise ValueError('Prepared execution changed its accepted worker declaration')
                return binding
            state=worker_research.load(self.config,recover=True)
            updated,binding=worker_research.prepare(self.config,state,mechanism)
            self._research_state=updated
            if _research_publish:
                worker_research.publish(self.config,state,updated)
            elif self._preparation_node_held and updated != state:
                self._pending_declaration = (state,updated)
            return binding
        from . import breadth
        opportunities=breadth.validate(self.config.get('breadth'))
        rows={row['mechanism_ref']:row for row in opportunities['mechanisms']} if opportunities else {}
        try:
            prior=[self.accepted(path.name,_validated_breadth=True,_breadth_rows=rows) for path in calls
                if not path.name.startswith('probe-')]
        except (json.JSONDecodeError,UnicodeDecodeError) as error:
            raise IntegrityError('Accepted execution binding is malformed') from error
        return breadth.admit(opportunities,mechanism,self.config['scope'],prior)

    @_configuration_effect
    def preflight(self, *, expected_calls, mechanism=None, review_facts=None, defer_declaration=False, debug_probe=False):
        from . import storage_policy as storage
        from . import worker_research
        if worker_research.enabled(self.config):_require_new_execution(self.config)
        with self.admission_lease(context=storage.Deadline(self.config['max_seconds'])):
            # External preparation can acquire effects; callers defer
            # declaration publication until external preparation starts or
            # in-process Local acceptance commits.
            return self.admission_binding(mechanism,expected_calls=expected_calls,_research_publish=not defer_declaration,
                review_facts=review_facts,debug_probe=debug_probe)

    @_configuration_effect
    def commit_pending_declaration(self, *, context=None):
        if self._pending_declaration is None:
            return
        from . import worker_research
        with self.admission_lease(context=context):
            if self._pending_declaration is not None:
                worker_research.publish(self.config, *self._pending_declaration)
                self._pending_declaration = None

    def accept(self, descriptor, metadata, interface, *, expected_calls=None, mechanism=None, recovery_admission=None, recovery_binding=None, operation_context=None, _local_preparation=False):
        if self.config.get('extract_probe_only') is True:
            raise UnsupportedExecution('Extraction consultations require the explicit exp run --probe CLI.')
        if self.config.get('review_probe_only') is True:
            raise UnsupportedExecution('Delivery review does not permit descriptor acceptance APIs; use exp run --probe.')
        from . import experiment_client
        return self._accept(descriptor,metadata,interface,expected_calls=expected_calls,mechanism=mechanism,
            recovery_admission=recovery_admission,recovery_binding=recovery_binding,operation_context=operation_context,
            _local_preparation=_local_preparation,
            client_facts=experiment_client.load_input_facts(self.config, metadata.get('source_script')))

    @_configuration_effect
    def _accept(self, descriptor, metadata, interface, *, client_facts, expected_calls=None, mechanism=None, recovery_admission=None, recovery_binding=None, preflight_binding=None, preflight_review=None, operation_context=None, _local_preparation=False):
        """Snapshot inputs before the short accept.lock publication section."""
        from . import worker_research
        if not (worker_research.enabled(self.config) and recovery_admission is not None):
            _require_new_execution(self.config,debug_probe_job=client_facts['job'] if metadata.get('debug_probe') is True else None)
        from .protocol import require_scope
        require_scope(self.config['scope'])
        from . import contracts as c, storage_policy as storage
        from . import preparation_recovery, experiment_client
        operation_context = storage.Deadline(self.config['max_seconds'],operation_context)
        instance=client_facts['root']
        inventory = storage.Inventory(self.config.get('storage_policy'),context=operation_context)
        if 'result_declaration' in metadata:
            validate_result_declaration(metadata['result_declaration'])
        original=proof(descriptor.local_path,context=operation_context)
        if original['size_bytes']!=descriptor.size_bytes:
            raise IntegrityError('Prepared execution input changed')
        destination=self.root/'calls'/descriptor.name
        direct_input=_direct_execution_input(self.config,metadata,descriptor.model_dump(mode='json'),original,client_facts=client_facts)
        source_proof=original if direct_input else dict(path=str(destination/'source.py'),size_bytes=descriptor.size_bytes)
        accepted = dict(metadata, call_id=descriptor.name, scope=self.config['scope'],
            source_script=metadata.get('source_script',descriptor.local_path) if direct_input else descriptor.local_path, script=source_proof,native_attempt=self.config.get('native_attempt'),
            prepared=descriptor.model_dump(mode='json'), interface=interface)
        if 'timeout_seconds' in accepted and recovery_admission is None:
            review=preflight_review if preflight_review is not None else review_status(self.config)
            research=review.get('research_wall_deadline')
            balance=_execution_budget_deadline(self.config,review)
            if balance is not None:
                if research is not None and research['boot_id']!=balance['boot_id']:
                    raise IntegrityError('Host research cutoffs belong to different boots')
                if research is None or balance['at_boottime']<research['at_boottime']:research=balance
            if research is not None:accepted['execution_research_deadline']=dict(research)
        if instance is not None:
            job=c.read(c.regular(instance/'jobs'/f'{self.config["scope"]["step"]:03d}.json'))
            if job.get('project') is not None:
                if 'base_identity' in accepted:_validate_base_identity(job['project'],accepted)
                accepted['base_identity']=dict(job['project']['base_identity'])
            else:_validate_base_identity(None,accepted)
        elif 'base_identity' in accepted:
            raise IntegrityError('Standalone execution cannot supply a project identity')
        import shutil,tempfile
        self.root.mkdir(parents=True,exist_ok=True)
        directory=Path(tempfile.mkdtemp(prefix='.prepared-',dir=self.root))
        source = directory / 'source.py'
        host_preparation=None
        try:
            if direct_input:verify_scientific_inputs(accepted,config=self.config,context=operation_context)
            # Only the live built-in local dispatch knows prepare had no external
            # effect. A missing accepted/process file is never recovery evidence.
            if not _local_preparation:
                host_preparation=preparation_recovery.bind_snapshot(self.config,directory,descriptor,accepted,context=operation_context)
            if host_preparation is not None:accepted['host_preparation']=host_preparation
            files = metadata.get('snapshot_files', [])
            if not isinstance(files,list):raise ValueError('Managed input inventory required')
            if not files:inventory.file(descriptor.size_bytes)
            for item in files:
                inventory.entry();inventory.file(item['size_bytes'])
            frozen_sources = {}
            def bind_input(identity, target):
                source_path = Path(identity['path'])
                previous = frozen_sources.get(identity['path'])
                if previous is not None:
                    if previous[0] != identity:
                        raise IntegrityError('Managed input changed before acceptance')
                    source_path = previous[1]
                c._bind_original(source_path, target, context=operation_context,
                    root=self.storage_root(), policy=self.config.get('storage_policy'),
                    size_bytes=identity['size_bytes'],
                    source_kind='managed_frozen' if previous is not None else 'mutable')
                if previous is None:
                    if proof(identity['path'],context=operation_context) != identity:
                        raise IntegrityError('Managed input changed during acceptance')
                    frozen_sources[identity['path']] = (identity, target)
            if not direct_input:
                bind_input(original, source)
            seen = set()
            for item in files:
                name = item['name']; relative = Path(name)
                if (not isinstance(name, str) or relative.is_absolute() or '..' in relative.parts
                        or relative.as_posix() != name or not relative.parts or name in seen):
                    raise ValueError('Managed input path is not canonical')
                seen.add(name)
                original=proof(item['path'],context=operation_context)
                if any(original[key]!=item[key] for key in ('size_bytes','file_stat') if key in item):
                    raise IntegrityError('Managed input changed before acceptance')
                target=directory/'inputs'/relative
                if direct_input:
                    saved=experiment_client._observe_input_reference(self.config,item['path'],facts=client_facts)
                    if any(saved.get(key)!=item.get(key) for key in ('path','size_bytes','file_stat')):
                        raise IntegrityError('Code data inventory differs from its frozen scientific input')
                else:
                    bind_input(original, target)
            with self.admission_lease(context=operation_context):
                review_facts={}
                binding=self.admission_binding(mechanism,expected_calls=expected_calls,
                    recovery_admission=recovery_admission,recovery_binding=recovery_binding,
                    preflight_binding=preflight_binding,_research_publish=True,review_facts=review_facts,
                    debug_probe=accepted.get('debug_probe') is True)
                if 'timeout_seconds' in accepted and review_facts.get('research_wall_deadline') is not None:
                    earlier=accepted.get('execution_research_deadline')
                    current=review_facts['research_wall_deadline']
                    if (earlier is None or earlier['boot_id']!=current['boot_id']
                            or earlier['at_boottime']>current['at_boottime']):
                        raise ReviewRequired('Research execution deadline changed during preparation; no call was accepted')
                from . import worker_research
                if worker_research.enabled(self.config) and self.config.get('host_execution_authority') is not None:
                    allocation=c.read(c.regular(instance/'execution-authority/calls'/descriptor.name/'allocation.json'))
                    if allocation.get('binding',{}).get('mechanism_binding')!=binding:
                        raise ConcurrentExecution('Original execution allocation changed its exact worker declaration')
                if binding is not None:accepted['mechanism_binding']=binding
                if direct_input:
                    verify_scientific_inputs(accepted,config=self.config,context=operation_context)
                    if proof(descriptor.local_path,context=operation_context)!=accepted['script']:
                        raise IntegrityError('Accepted code export changed during preparation')
                window = _ADMISSION_WINDOW.get()
                if _local_preparation and self.config.get('holdout_pool') and window is not None:
                    from . import host_clock
                    if window['cancelled']():
                        raise _AdmissionEnded('The host cancelled this request before acceptance.')
                    if window['cutoff'] is not None and host_clock.boottime() >= window['cutoff']:
                        raise _AdmissionEnded('The research deadline expired before acceptance.')
                if self._pending_declaration is not None:
                    worker_research.publish(self.config,*self._pending_declaration)
                    self._pending_declaration = None
                write(directory/'accepted.json',accepted,root=self.storage_root(),
                    policy=self.config.get('storage_policy'),context=operation_context)
                destination.parent.mkdir(exist_ok=True)
                ctx=_SUBMISSION_LEDGER_CONTEXT.get()
                if ctx is not None:
                    ctx.bind_call(descriptor.name)
                from . import instance_archive
                instance_archive._publish(directory,destination)
                display_accepted=dict(accepted,_display_first_call=expected_calls==[])
                self.live_status(descriptor.name,'accepted',accepted=display_accepted)
        finally:
            if directory.exists():
                if _local_preparation:
                    try:shutil.rmtree(directory)
                    except OSError as error:
                        raise LocalPreparationCleanupError('Local temporary preparation cleanup failed before submission') from error
                elif host_preparation is None:shutil.rmtree(directory)
                elif not (directory/'accepted.json').exists():
                    preparation_recovery.discard_owned_snapshot(self.config,host_preparation,
                        reason='Original writer cleanup after incomplete acceptance',context=storage.Deadline(65))
        return accepted

    @_configuration_effect
    def publish(self, call_id, filename, value):
        return self._publish_receipt(call_id,filename,value)

    def _publish_receipt(self,call_id,filename,value,*,submission_state='submitted'):
        from .protocol import require_scope
        require_scope(self.config['scope'])
        if filename not in {'process.json', 'terminal.json', 'completed.json','submission.json','collected.json','submission-retirement.json'}:
            raise ValueError('Unknown execution receipt')
        directory = self.directory(call_id)
        accepted = json.loads(read(directory / 'accepted.json'))
        self._write_accepted_receipt(directory, accepted, filename, value, submission_state=submission_state)

    def _write_accepted_receipt(self, directory, accepted, filename, value, *, submission_state='submitted'):
        """Publish inside the owning record transaction and return the bound receipt."""
        call_id = directory.name
        if accepted['scope'] != self.config['scope'] or accepted['call_id'] != call_id:
            raise IntegrityError('Execution receipt escaped its accepted scope')
        value=dict(value,call_id=call_id,scope=self.config['scope'])
        if 'mechanism_binding' in accepted:
            if 'mechanism_binding' in value and value['mechanism_binding']!=accepted['mechanism_binding']:
                raise IntegrityError('Execution receipt changed scientific mechanism')
            value=dict(value,call_id=call_id,scope=self.config['scope'],mechanism_binding=accepted['mechanism_binding'])
        # These receipts retain dispatched identities, cleanup and terminal or
        # permanent-retirement facts. Content quota exhaustion must not erase
        # recovery information after a real side effect. Admission and retained
        # payloads/logs remain quota-bound; receipt bytes count in the next scan.
        write(directory / filename, value)
        state=({'submission.json':submission_state,
            'submission-retirement.json':'not_submitted'}.get(filename))
        if filename=='process.json':
            # The launch owner acquired this identity after starting the child.
            # This is an observation at publication time, never a UI /proc probe.
            if (all(type(value.get(key)) is int and value[key]>0
                    for key in ('pid','start_ticks','pgid','sid'))
                    and isinstance(value.get('boot_id'),str) and value['boot_id'].strip()
                    and isinstance(value.get('state'),str) and len(value['state'])==1
                    and value['state']!='Z'
                    and value.get('task_ref')==dict(path=str(directory/'accepted.json'))):
                state='running'
        if filename in {'terminal.json','completed.json','collected.json'}:
            state=value.get('native_state') or value.get('status') or 'unknown'
        if state is not None:self.live_status(call_id,state,accepted=accepted)
        return value

    def _accepted_document(self,directory):
        """Read one exact accepted identity without loading its scientific originals."""
        value=json.loads(read(directory/'accepted.json'))
        if (not isinstance(value,dict) or value.get('call_id')!=directory.name
                or not isinstance(value.get('scope'),dict) or type(value['scope'].get('step')) is not int
                or value['scope']!=self.config['scope']):
            raise IntegrityError('Accepted execution binding changed')
        if ('debug_probe' in value and value['debug_probe'] is not True
                or directory.name.startswith('probe-') != (value.get('debug_probe') is True)):
            raise IntegrityError('Accepted diagnostic probe identity changed')
        if ('extract_probe' in value or self.config.get('extract_probe_only') is True) and (
                value.get('extract_probe') is not True or self.config.get('extract_probe_only') is not True
                or value.get('debug_probe') is not True or value['scope'].get('role') not in {'E','A'}
                or 'review_probe_candidate' in value):
            raise IntegrityError('Accepted extraction probe identity changed')
        return value

    def accepted(self,call_id,*,_validated_breadth=False,_breadth_rows=None):
        """Read accepted control identity without reopening scientific payloads."""
        value=self._accepted_document(self.directory(call_id))
        from . import breadth
        from . import worker_research
        try:
            if worker_research.enabled(self.config):
                if 'debug_probe' in value and ('mechanism_binding' in value or 'result_declaration' in value):
                    raise ValueError('Invalid diagnostic probe binding')
                worker_research.accepted_binding(value, self.config['scope'])
            elif 'debug_probe' in value:
                review_probe = (self.config.get('review_probe_only') is True
                    and self.config['scope'].get('role')=='A'
                    and isinstance(value.get('review_probe_candidate'),dict))
                if (not (review_probe or value.get('extract_probe') is True)
                        or 'mechanism_binding' in value
                        or 'result_declaration' in value):
                    raise ValueError('Invalid diagnostic probe binding')
            else:
                breadth.check_binding(self.config.get('breadth'), value.get('mechanism_binding'), self.config['scope'],
                    _validated=_validated_breadth, _rows=_breadth_rows)
        except ValueError as error:raise IntegrityError('Accepted scientific mechanism binding changed') from error
        if 'debug_probe' in value:
            from . import contracts as c, experiment_client
            instance = experiment_client.root_for_configuration(self.config, allow_standalone=True)
            if instance is not None:
                job = c.read(c.regular(instance / 'jobs' / f'{self.config["scope"]["step"]:03d}.json'))
                try:
                    validate_probe_job_eligibility(job, value, self.config['scope'])
                except ValueError as error:
                    raise IntegrityError('Accepted scientific mechanism binding changed') from error
        parent=value.get('parent')
        if not isinstance(parent,dict) or 'candidate_id' not in parent:
            raise IntegrityError('Published execution parent is malformed')
        candidate=parent['candidate_id']
        from . import candidate_refs
        if candidate is not None and not candidate_refs.valid_parent_id(candidate):
            raise IntegrityError('Published execution parent is malformed')
        if 'code_version' in value:_code_version_binding(self.config,value)
        else:
            from . import contracts as c, experiment_client
            instance=experiment_client.root_for_configuration(self.config,allow_standalone=True)
            if instance is not None:
                job=c.read(c.regular(instance/'jobs'/f'{self.config["scope"]["step"]:03d}.json'))
                _validate_base_identity(job.get('project'),value)
            elif 'base_identity' in value:
                raise IntegrityError('Standalone execution cannot supply a project identity')
        return value

    @_configuration_effect
    def bind_external(self,call_id,external_id,state,*,_after_submit=False):
        if not isinstance(external_id,str) or not ID.fullmatch(external_id):
            raise IntegrityError('Submitted external execution identity is invalid')
        accepted=self.accepted(call_id)
        value=dict(call_id=call_id,external_run_id=external_id,scope=self.config['scope'])
        if 'mechanism_binding' in accepted:value['mechanism_binding']=accepted['mechanism_binding']
        path=self.directory(call_id)/'submission.json'
        if path.exists():
            if json.loads(read(path))!=value:raise IntegrityError('Original external execution identity changed')
            if _after_submit:accepted=dict(accepted,_display_same_submit=True)
            self.live_status(call_id,state,accepted=accepted)
        else:
            # Bind the durable original first, then display this observation once.
            self._publish_receipt(call_id,'submission.json',value,
                submission_state=state if state is not None else 'unknown')
        return external_id,state

    def external(self,call_id):
        return external_for_accepted(self.directory(call_id),self.accepted(call_id))

    def state(self,call_id):
        """Canonical completion only; process observation belongs to an implementation."""
        self.accepted(call_id)
        path=self.directory(call_id)/'completed.json'
        if not path.exists():return 'unknown'
        completed=json.loads(read(path))
        return self.state_from_completed(call_id, completed)

    def state_from_completed(self, call_id, completed):
        """Classify the completion already loaded for this accepted call."""
        if not isinstance(completed,dict) or completed.get('call_id')!=call_id or completed.get('scope')!=self.config['scope']:
            raise IntegrityError('Completed execution binding changed')
        if 'native_state' in completed:
            state=completed['native_state']
            if (not isinstance(state,str) or state not in {'succeeded','failed','cancelled'}
                    or execution_status(state)!=completed.get('status')):
                raise IntegrityError('Completed execution native terminal state changed')
            return state
        return {'known_success':'succeeded','known_failed':'failed','unknown':'unknown'}.get(completed.get('status'),'unknown')


def _next_call_ordinal(paths, pattern):
    highest = len(paths)
    for path in paths:
        match = re.match(pattern, path.name)
        if match is not None:
            ordinal = int(match.group(1))
            if ordinal > highest:
                highest = ordinal
    return highest + 1


def partition_calls(records):
    """Split published call IDs without loading diagnostic or scientific originals."""
    scientific, probes = [], []
    for path in records.calls():
        if path.name.startswith('probe-'):
            probes.append(path)
        else:
            scientific.append(path)
    return scientific, probes


def external_for_accepted(directory,accepted):
    call_id=accepted['call_id']
    path=directory/'submission.json'
    if not path.exists():return None
    value=json.loads(read(path))
    if (not isinstance(value,dict) or value.get('call_id')!=call_id
            or value.get('scope')!=accepted['scope']
            or value.get('mechanism_binding')!=accepted.get('mechanism_binding')
            or not isinstance(value.get('external_run_id'),str)
            or not ID.fullmatch(value['external_run_id'])):
        raise IntegrityError('External execution binding changed')
    return value['external_run_id']


def bound_call_outcome(config, call_id, *, read_only=False):
    """Observe an exact ledger-bound Local call, without creating a lock or receipt.

    The caller owns the original ledger/configuration binding. Absence is useful
    only while both existing admission locks exclude the original publisher.
    A published namespace is never proof that execution did not start.
    """
    if config['execution_interface'].get('executor')!='local_execution:command':return None
    if not isinstance(call_id,str) or not ID.fullmatch(call_id) or call_id in {'.','..'}:
        raise IntegrityError('Exact ledger-bound execution identity required')
    records=Records(config)
    unknown=dict(status='unknown',call_id=call_id,
        note='The original Local publication or writer observation is unconfirmed; reconcile this same call and never rerun or resubmit.')
    node_lock=records.root/'node.lock'
    accept_lock=(Path(config['admission']['directory'])/'accept.lock'
        if config.get('admission',{}).get('mode')=='soft' else records.root/'accept.lock')
    with ExitStack() as observation:
        identities=[]
        try:
            for path in (node_lock,accept_lock):
                if path.resolve()!=path:return unknown
                fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW)
                observation.callback(os.close,fd)
                identity=os.fstat(fd)
                if not stat.S_ISREG(identity.st_mode):return unknown
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                identities.append((path,identity.st_dev,identity.st_ino))
            def stable():
                for path,device,inode in identities:
                    current=path.lstat()
                    if not stat.S_ISREG(current.st_mode) or (current.st_dev,current.st_ino)!=(device,inode):return False
                return True
            if not stable():return unknown
            directory=records.root/'calls'/call_id
            if directory.resolve()!=directory:return unknown
            try:published=directory.lstat()
            except FileNotFoundError:
                if not stable():return unknown
                return dict(status='known_not_started',accepted=False,call_id=call_id,
                    note='The original Local call was bound but its call directory was never published. No execution was accepted; preserve this original identity.')
            if not stat.S_ISDIR(published.st_mode):return unknown
            try:accepted=records.accepted(call_id)
            except (OSError,ValueError,KeyError,TypeError):return unknown
            if (accepted.get('native_attempt')!=config.get('native_attempt')
                    or accepted.get('interface')!=config['execution_interface']):return unknown
            for name in ('process.json','terminal.json','completed.json','execution-observation.json'):
                path=directory/name
                if path.exists() or path.is_symlink():return None
            if not stable():return unknown
            return dict(status='unknown',accepted=True,call_id=call_id,
                note='The original Local call was accepted, but process startup is unconfirmed. A missing process receipt does not prove that it never started; reconcile this same call and never rerun or resubmit.')
        except (OSError,ValueError,KeyError,TypeError):return unknown


def dispatch(config, script, *, parent=None, new=False, change=None, mechanism=None, command_options=None, code_directory=None):
    """Convenience input path; neutral callers may provide a descriptor directly."""
    from . import experiment_client
    if config.get('extract_probe_only') is True:
        raise UnsupportedExecution('Extraction consultations require the explicit exp run --probe CLI.')
    if config.get('review_probe_only') is True:
        raise UnsupportedExecution('Delivery review requires the explicit exp run --probe CLI.')
    with instance_owner.lease_for_configuration(config):
        return _dispatch_script(config,script,parent=parent,new=new,change=change,mechanism=mechanism,
            command_options=command_options,code_directory=code_directory,client_facts=experiment_client.load_input_facts(config, script))


def _dispatch_script(config,script,*,client_facts,parent=None,new=False,change=None,mechanism=None,command_options=None,code_directory=None,debug_probe=False,review_probe_candidate=None):
    """Consume the dispatch owner's already acquired scientific input facts."""
    from . import experiment_client
    with instance_owner.lease_for_configuration(config):
        if (code_directory is not None or debug_probe) and (
                client_facts['root'] is None or config.get('scope',{}).get('role')!='W'
                and not (debug_probe and _restricted_probe_client(config))):
            raise CallerError('--code-dir and --probe require current-W code inside the assigned task workspace.')
        if '\0' in os.fspath(script):raise CallerError('Script or payload path cannot contain NUL bytes.')
        logical=(experiment_client._observe_code_path(script,facts=client_facts)
            if client_facts['root'] is not None and config.get('scope',{}).get('role')=='W' else Path(script).absolute())
        reference=experiment_client._observe_input_reference(config,logical,facts=client_facts)
        source=experiment_client._observe_payload_path(config,logical,facts=client_facts);item=proof(source)
        if str(source)==reference['path'] and item!=reference:
            raise IntegrityError('Scientific payload changed after its saved input binding was checked')
        payload=LocalFileDescriptor(name='input',local_path=str(source),size_bytes=item['size_bytes'],media_type='application/octet-stream')
        return _dispatch_descriptor_operation(config,payload,parent=parent,new=new,change=change,mechanism=mechanism,
            command_options=command_options,_source_script=str(logical),code_directory=code_directory,
            debug_probe=debug_probe,review_probe_candidate=review_probe_candidate,client_facts=client_facts)


def local_launch_refused(terminal):
    """Positive dispatch-owner evidence. Missing process records prove nothing."""
    return (isinstance(terminal,dict) and terminal.get('launch_sent') is False
        and terminal.get('launch_stage') in ('preparation','spawn')
        and isinstance(terminal.get('launch_diagnostic'),str) and bool(terminal['launch_diagnostic'])
        and terminal.get('cleanup_confirmed') is True and terminal.get('transport_complete') is False
        and 'returncode' in terminal and terminal['returncode'] is None)


def local_process_status(terminal):
    """A confirmed nonzero exit is failure even when output transport stopped."""
    if not isinstance(terminal,dict) or terminal.get('cleanup_confirmed') is not True:
        return 'unknown'
    if 'launch_sent' in terminal:
        return 'known_failed' if local_launch_refused(terminal) else 'unknown'
    code=terminal.get('returncode')
    if type(code) is not int:return 'unknown'
    if code!=0 or terminal.get('deadline_reached') is True and type(terminal.get('timeout_seconds')) is int:
        return 'known_failed'
    return 'known_success' if terminal.get('transport_complete') is True else 'unknown'


def local_process_error(terminal):
    """Fixed public diagnostics for observed process facts and missing evidence."""
    if not isinstance(terminal,dict):
        return dict(code='terminal_evidence_missing',diagnostic='Original local process has no terminal receipt; its exit and cleanup are unconfirmed.')
    if local_launch_refused(terminal):
        code='execution_time_limit' if terminal.get('deadline_reached') is True else 'local_launch_failed'
        note=terminal['launch_diagnostic']
    elif terminal.get('cleanup_confirmed') is not True:
        code,note='execution_cleanup_unknown','Original local process group cleanup is unconfirmed.'
    elif type(terminal.get('returncode')) is not int:
        code,note='execution_returncode_unknown','Original local process exit status is unavailable.'
    elif terminal.get('deadline_reached') is True:
        code,note='execution_time_limit','Original local command reached its execution time limit.'
    elif terminal.get('storage_limit_reached') is True:
        code,note='execution_log_storage_limit','Original local command exceeded its retained log storage limit.'
    elif terminal.get('returncode')!=0:
        code,note='execution_nonzero_exit','Original local command exited with a nonzero status.'
    elif terminal.get('transport_complete') is not True:
        code,note='execution_transport_incomplete','Original local process exited, but its output transport is incomplete; success is unverified.'
    else:return None
    result=dict(code=code,diagnostic=note,cleanup_confirmed=terminal.get('cleanup_confirmed') is True,
        transport_complete=terminal.get('transport_complete') is True)
    if type(terminal.get('returncode')) is int:
        result['returncode']=terminal['returncode']
        if terminal['returncode']<0:result['signal']=-terminal['returncode']
    return result


def _local_transport_receipt(interface, completed):
    # Retained receipts from the retired domain plugin still carry its old ID.
    # This read-only projection must not resolve or start an executor.
    executor = interface.get('executor')
    return (executor == 'local_execution:command'
        or executor == 'cov_execution:experiment'
        and completed.get('result', {}).get('diagnostic') == 'cov_receipt_unavailable')


def local_terminal_status(accepted, completed, terminal, *, historical=False):
    """Classify exact local originals, including legacy unknown failure receipts."""
    if not isinstance(completed,dict) or not isinstance(terminal,dict):return 'unknown'
    if any(value.get(key)!=accepted.get(key) for value in (completed,terminal)
           for key in ('call_id','scope','mechanism_binding')):return 'unknown'
    if local_launch_refused(terminal) and (completed.get('launch_sent') is not False
            or completed.get('outputs')!=[] or completed.get('result',{}).get('status')!='not_started'):
        return 'unknown'
    if historical and terminal.get('transport_complete') is not True:return 'unknown'
    expected=local_process_status(terminal)
    if completed.get('returncode',terminal.get('returncode'))!=terminal.get('returncode'):return 'unknown'
    if completed.get('status')==expected:return expected
    # Old Local producers bound known failure to complete output transport.
    # Reconcile the same immutable receipt; no new command or success is inferred.
    if (expected=='known_failed' and completed.get('status')=='unknown'
            and terminal.get('transport_complete') is not True
            and not historical
            and _local_transport_receipt(accepted.get('interface',{}), completed)):
        return expected
    return 'unknown'


def local_terminal_result(accepted,completed,terminal):
    """Derive a current view without changing any retained completion bytes."""
    status=local_terminal_status(accepted,completed,terminal)
    result=dict(completed,status=status)
    error=local_process_error(terminal)
    if error is not None:result['public_error']=error
    return result


def verify_observation(value, original, *, interface=None, context=None, verify_files=True, source=None):
    """Verify frozen control facts using exact bytes, never a live backend query."""
    if type(verify_files) is not bool:raise ValueError('Explicit observation file verification required')
    def reference(item):
        if (not isinstance(item,dict) or not isinstance(item.get('path'),str) or not item['path']
                or type(item.get('size_bytes')) is not int or item['size_bytes']<0
                or 'file_stat' in item and (not isinstance(item['file_stat'],list) or len(item['file_stat'])!=4
                    or any(type(part) is not int for part in item['file_stat'])
                    or item['file_stat'][2]!=item['size_bytes'])):
            raise IntegrityError('Execution observation original fingerprint is unavailable')
    def bound(item):
        reference(item)
        data=original(item)
        if isinstance(data,Path):
            changed=not _matches_retained_file(proof(data,context=context),item)
        else:changed=len(data)!=item['size_bytes']
        if changed:raise IntegrityError('Execution observation original changed')
        return data
    def decoded(item):
        data=bound(item)
        if isinstance(data,Path):
            with data.open(encoding='utf-8') as stream:return json.load(stream)
        return json.loads(data)
    if not isinstance(value,dict) or value.get('version')!=OBSERVATION_VERSION:
        raise IntegrityError('Execution observation version unavailable')
    if (value.get('interface',{}).get('projection_contract') is not None
            and not {'public_result','scientific_outputs','scientific_source'} <= set(value)):
        raise IntegrityError('Frozen scientific projection contract is incomplete')
    accepted=decoded(value['accepted']);completed=decoded(value['completed'])
    submission=decoded(value['submission'])
    if accepted.get('debug_probe') is True:
        _validate_probe_result(accepted)
        _validate_probe_result(completed)
        _validate_probe_result(value.get('public_result',{}))
        timeout=accepted.get('timeout_seconds')
        if type(timeout) is not int or timeout < 1:
            raise IntegrityError('Debug probe lost its exact bounded timeout')
        directory=Path(accepted['interface']['config_record']['record_dir'])/'calls'/accepted['call_id']
        if accepted['interface'].get('result_protocol')!=LOCAL_RESULT_PROTOCOL:
            raise IntegrityError('Debug probe requires the retained local log contract')
        for item in value.get('outputs',[]):
            if (not _probe_log_original(item.get('path'),directory)
                    or not _probe_log_original((item.get('source') or {}).get('path'),directory)):
                raise IntegrityError('Debug probes retain logs only; collected original is not stdout or stderr')
        if value.get('scientific_source') is not None:
            raise IntegrityError('Debug probes retain logs only; scientific source is forbidden')
        for item in value.get('scientific_outputs',[]):
            if item.get('name') not in {'execution-logs/stdout.txt','execution-logs/stderr.txt'}:
                raise IntegrityError('Debug probes retain logs only; scientific output is not a projected log')
    terminal=(decoded(value['native_terminal'])
        if value.get('interface',{}).get('terminal_evidence')=='local_process' else None)
    terminal_status=(local_terminal_status(accepted,completed,terminal) if terminal is not None else completed.get('status'))
    if (value.get('interface')!=accepted.get('interface') or interface is not None and value.get('interface')!=interface
            or value.get('status') not in {'known_success','known_failed'}
            or value['status']!=terminal_status
            or value.get('external_run_id')!=submission.get('external_run_id')
            or not isinstance(value.get('external_run_id'),str)):
        raise IntegrityError('Execution observation differs from accepted interface or terminal result')
    if ('native_state' in completed or 'native_state' in value):
        state=completed.get('native_state')
        if (not isinstance(state,str) or state not in {'succeeded','failed','cancelled'} or value.get('native_state')!=state
                or execution_status(state)!=value['status']):
            raise IntegrityError('Execution observation differs from the native terminal state')
    for row in (accepted,completed,submission):
        if any(row.get(key)!=value.get(key) for key in ('call_id','scope','mechanism_binding')):
            raise IntegrityError('Execution observation escaped its accepted owner')
    source_version=value.get('source_code_version');metadata=None
    if 'source_code_version' in value:
        from . import code_versions
        try:code_versions._version(source_version)
        except (KeyError,TypeError,ValueError) as error:
            raise IntegrityError('Scientific source code version is malformed') from error
        body=value['interface'].get('config_record')
        if not isinstance(body,dict) or body.get('scope')!=accepted['scope']:
            raise IntegrityError('Scientific source code version has no exact frozen configuration')
        config=dict(body,execution_interface=value['interface'])
        metadata=(_source_control_metadata(config,accepted,source=source)
            if accepted.get('execution_authority') is not None else None)
        if 'code_version' in accepted:
            _code_version_binding(config,accepted,source=source)
            expected_version=accepted['code_version']
            if metadata is not None and metadata['code_version'] not in (None,expected_version):
                raise IntegrityError('Scientific source has conflicting accepted and compiler code versions')
        elif accepted.get('execution_authority') is not None:
            expected_version=metadata['code_version']
            if expected_version is None:raise IntegrityError('Scientific source code version has no exact compiler')
        else:raise IntegrityError('Scientific source code version has no accepted original binding')
        if source_version!=expected_version:
            raise IntegrityError('Scientific source code version differs from its exact original')
    science,controls=_observation_file_roles(value,accepted,completed,
        source_controls=metadata['control_paths'] if metadata is not None else ())
    if accepted.get('execution_authority') is not None:bound(accepted['execution_authority'])
    if isinstance(accepted.get('tcad'),dict):bound(accepted['script'])
    for item in [*value['proofs'],*value['outputs']]:
        reference(item);reference(item['source'])
        if verify_files or item['path'] in controls or item['source']['path'] in controls or item['source'] not in science:bound(item)
        if verify_files or item['source']['path'] in controls:bound(item['source'])
        if item['source']['size_bytes']!=item['size_bytes']:
            raise IntegrityError('Collected observation differs from its declared descriptor')
    if [item['source'] for item in value['proofs']]!=completed.get('proofs'):
        raise IntegrityError('Retained backend proofs differ from the original completion descriptors')
    for item in value['outputs']:
        descriptor=LocalFileDescriptor.model_validate(item['descriptor'])
        if (descriptor.name!=item['name'] or descriptor.local_path!=item['source']['path']
                or descriptor.size_bytes!=item['size_bytes']):
            raise IntegrityError('Retained collection differs from its original descriptor')
    scientific_source=value.get('scientific_source')
    if scientific_source is not None:
        reference(scientific_source);reference(scientific_source['source'])
        if ('source_code_version' in value and 'code_version' in accepted
                and {key:scientific_source['source'].get(key) for key in ('path','size_bytes','file_stat')}
                    ==_code_export_entry(_code_version_binding(config,accepted,source=source),accepted)):
            raise IntegrityError('Scientific code source retained its temporary export instead of its code version')
        if verify_files or scientific_source['path'] in controls or scientific_source['source']['path'] in controls:bound(scientific_source)
        if verify_files or scientific_source['source']['path'] in controls:bound(scientific_source['source'])
        if scientific_source['size_bytes']!=scientific_source['source']['size_bytes']:
            raise IntegrityError('Scientific source lost its retained original')
    if 'public_result' in value:
        public=_run_view(value['public_result'])
        if public.get('status')!=value['status'] or 'call_id' in public and public['call_id']!=value['call_id']:
            raise IntegrityError('Frozen public result differs from the original call')
    _validate_author_file_failure(value,accepted)
    names=set()
    for item in value.get('scientific_outputs',[]):
        reference(item);reference(item['source'])
        if verify_files or item['path'] in controls or item['source']['path'] in controls:bound(item)
        if verify_files or item['source']['path'] in controls:bound(item['source'])
        descriptor=LocalFileDescriptor.model_validate(item['descriptor'])
        name=Path(descriptor.name)
        if (descriptor.name in names or name.is_absolute() or '..' in name.parts or not name.parts
                or name.as_posix()!=descriptor.name or '\\' in descriptor.name
                or descriptor.name!=item['name'] or descriptor.local_path!=item['source']['path']
                or item['size_bytes']!=descriptor.size_bytes
                or item['source']['size_bytes']!=item['size_bytes']):
            raise IntegrityError('Frozen scientific output lost its exact descriptor')
        names.add(descriptor.name)
    registered=_frozen_registered_candidate_view(value)
    if registered and (type(registered.get('candidate_ids_omitted_count',1)) is not int
            or registered!=_registered_candidate_view(accepted,completed,
                value.get('scientific_outputs',[]),status=value['status'])):
        raise IntegrityError('Frozen candidate identities differ from their exact declarations')
    if value['interface'].get('terminal_evidence')=='local_process':
        if local_terminal_status(accepted,completed,terminal)!=value['status']:
            raise IntegrityError('Local observation lacks confirmed cleanup, transport or exit status')
    elif value['interface'].get('terminal_evidence')!='adapter_result':
        raise IntegrityError('Execution terminal evidence contract unavailable')
    return value['status']


def _retirement_capability(interface):
    rows=[row for row in interface.get('public_capabilities',[]) if row.get('key')==RETIREMENT_KEY]
    if (len(rows)!=1 or rows[0].get('schema_id')!=RETIREMENT_SCHEMA
            or type(rows[0].get('payload_schema_version')) is not int or rows[0]['payload_schema_version']!=1
            or rows[0].get('kind')!='execution_recovery' or rows[0].get('media_type')!='application/json'):
        raise UnsupportedExecution('Original permanent retirement capability is unavailable')
    return rows[0]


def _retirement_contract(contract,capability):
    if (not isinstance(contract,dict) or set(contract)!=set(RETIREMENT_CONTRACT)|{'backend_protocol'}
            or encoded({key:contract.get(key) for key in RETIREMENT_CONTRACT})!=encoded(RETIREMENT_CONTRACT)
            or not isinstance(contract.get('backend_protocol'),dict) or not contract['backend_protocol']):
        raise IntegrityError('Permanent retirement capability contract changed')
    raw=encoded(contract)
    if capability.get('size_bytes')!=len(raw):
        raise IntegrityError('Permanent retirement capability bytes differ from the frozen interface')
    return contract


def verify_retirement(value, original, *, interface=None, context=None, verify_files=True):
    """Verify an independent never-submitted fact, without a backend or budget IO."""
    if type(verify_files) is not bool:raise ValueError('Explicit retirement file verification required')
    def bound(item, *, authority=False):
        data=original(item)
        if isinstance(data,Path):
            if data.resolve()!=data:raise IntegrityError('Retirement original path changed')
            if not _matches_retained_file(proof(data,context=context),item):
                raise IntegrityError('Retirement original changed')
            data=data.read_bytes()
        if len(data)!=item['size_bytes']:
            raise IntegrityError('Retirement original changed')
        return data
    def decoded(item, *, authority=False):return json.loads(bound(item,authority=authority))
    if (not isinstance(value,dict) or type(value.get('version')) is not int or value['version'] not in {1,2}
            or value.get('kind')!='permanent_not_submitted'):
        raise IntegrityError('Permanent retirement contract is unavailable')
    accepted=decoded(value['accepted'])
    selected=accepted.get('interface')
    if (value.get('interface')!=selected or interface is not None and selected!=interface
            or value.get('capability')!=_retirement_capability(selected)
            or any(value.get(key)!=accepted.get(key) for key in ('call_id','scope','native_attempt','mechanism_binding'))
            or value.get('prepared')!=accepted.get('prepared')
            or value.get('authority')!=accepted.get('execution_authority')):
        raise IntegrityError('Retirement differs from the original accepted call')
    contract=_retirement_contract(value['contract'],value['capability'])
    prepared=value['prepared']
    script_path=(prepared.get('local_path') if 'code_version' in accepted else str(Path(value['accepted']['path']).parent/'source.py'))
    if (accepted['script'].get('path')!=script_path
            or prepared.get('name')!=value['call_id']
            or accepted['script'].get('size_bytes')!=prepared['size_bytes']):
        raise IntegrityError('Retirement prepared source differs from its original descriptor')
    science,controls=_observation_file_roles(None,accepted,{},directory=Path(value['accepted']['path']).parent)
    script={key:accepted['script'][key] for key in ('path','size_bytes','file_stat') if key in accepted['script']}
    if verify_files or script['path'] in controls or script not in science:
        bound(accepted['script'])
        if 'code_version' not in accepted:bound(dict(path=prepared['local_path'],size_bytes=prepared['size_bytes']))
    if isinstance(accepted.get('tcad'),dict):
        for key in ('prepared_ref','authority'):
            item=accepted['tcad'].get(key)
            if isinstance(item,dict) and 'path' in item:bound(item)
    decoded(value['authority'],authority=True)
    if value['version']==1:
        declared,_=registration(selected['executor'])
        if declared.legacy_retirement is None:
            raise UnsupportedExecution('Legacy retirement requires its original compatible evidence reader')
        declared.legacy_retirement(value,decoded,contract)
    else:
        assertion=decoded(value['assertion'])
        expected=dict(version=1,kind='permanent_not_submitted',
            **{key:value[key] for key in ('call_id','scope','accepted','prepared','authority','native_originals')})
        if assertion!=expected or not isinstance(value['native_originals'],list) or not value['native_originals']:
            raise IntegrityError('Normalized retirement differs from the exact original call')
        for item in value['native_originals']:bound(item)
    dispatch=value.get('dispatch_intent')
    if dispatch is not None:
        intent=decoded(dispatch)
        if (dispatch.get('path')!=accepted.get('submission_intent_path')
                or intent.get('call_id')!=value['call_id'] or intent.get('scope')!=value['scope']
                or intent.get('prepared')!=value['prepared'] or intent.get('authority')!=value['authority']):
            raise IntegrityError('Retirement changed the original dispatch intent')
    return dict(call_id=value['call_id'],scope=value['scope'],prepared=value['prepared'],
                accepted=value['accepted'],authority=value['authority'])


def retirement_originals(value,accepted):
    prepared=value['prepared']
    result=([value[key] for key in ('accepted','authority','request','response','protocol')]
        if value['version']==1 else [value['accepted'],value['authority'],value['assertion'],*value['native_originals']])
    result.extend([accepted['script'],dict(path=prepared['local_path'],size_bytes=prepared['size_bytes'])])
    if value.get('dispatch_intent') is not None:result.append(value['dispatch_intent'])
    return result


def retirement(config,call_id, *, verify_files=True):
    records=Records(config);directory=records.directory(call_id)
    path=directory/'submission-retirement.json'
    if not path.exists() and not path.is_symlink():return None
    value=json.loads(read(path));accepted=records.accepted(call_id)
    if (value.get('accepted',{}).get('path')!=str(directory/'accepted.json') or value.get('prepared')!=accepted['prepared']
            or records.external(call_id) is not None
            or any((directory/name).exists() or (directory/name).is_symlink()
                   for name in ('completed.json','terminal.json','execution-observation.json'))):
        raise IntegrityError('Permanent non-submission contradicts the original call')
    dispatch=Path(accepted['submission_intent_path'])
    if (dispatch.parent!=directory or dispatch.resolve()!=dispatch
            or (value.get('dispatch_intent') is None if dispatch.exists() else value.get('dispatch_intent') is not None)
            or dispatch.exists() and value['dispatch_intent'].get('path')!=str(dispatch)):
        raise IntegrityError('Retired call dispatch identity changed')
    verify_retirement(value,lambda item:Path(item['path']),interface=config['execution_interface'],verify_files=verify_files)
    return value


@_configuration_effect
def retire_original(config,adapter,call_id):
    if config.get('extract_probe_only') is True:
        raise UnsupportedExecution('Extraction consultations permit only original-call queries and reconciliation.')
    if config.get('review_probe_only') is True:
        raise UnsupportedExecution('Delivery review permits original-call queries and reconciliation only.')
    capability=_retirement_capability(config['execution_interface'])
    matches=[item for item in adapter.capabilities() if item.key==RETIREMENT_KEY]
    if len(matches)!=1:raise UnsupportedExecution('Original retirement declaration is unavailable')
    contract=_retirement_contract(json.loads(matches[0].content),capability)
    existing=retirement(config,call_id)
    if existing is not None:
        from . import execution_authority
        accounting=execution_authority.reconcile_resources(config,adapter,call_id)
        return dict(call_id=call_id,status='not_submitted',receipt=proof(Records(config).directory(call_id)/'submission-retirement.json'),
                    **(dict(resource_accounting=accounting) if accounting is not None else {}))
    method=getattr(adapter,'retire_original',None)
    if not callable(method):raise UnsupportedExecution('Original retirement method is unavailable')
    records=Records(config);directory=records.directory(call_id)
    try:
        with method(call_id) as evidence:
            if evidence.get('status')!='not_submitted':return evidence
            accepted=records.accepted(call_id)
            value=dict(version=2,kind='permanent_not_submitted',call_id=call_id,scope=accepted['scope'],
                native_attempt=accepted.get('native_attempt'),mechanism_binding=accepted.get('mechanism_binding'),
                interface=accepted['interface'],accepted=proof(directory/'accepted.json'),prepared=accepted['prepared'],
                authority=accepted['execution_authority'],capability=_retirement_capability(accepted['interface']),contract=contract,
                **{key:evidence[key] for key in ('assertion','native_originals','dispatch_intent')})
            verify_retirement(value,lambda item:Path(item['path']),interface=config['execution_interface'])
            path=directory/'submission-retirement.json'
            if path.exists():
                if json.loads(read(path))!=value:raise IntegrityError('Retirement publication changed')
            else:records.publish(call_id,'submission-retirement.json',value)
            retirement(config,call_id)
            from . import execution_authority
            accounting=execution_authority.reconcile_resources(config,adapter,call_id)
            return dict(call_id=call_id,status='not_submitted',receipt=proof(path),
                        **(dict(resource_accounting=accounting) if accounting is not None else {}))
    except BlockingIOError:
        return dict(call_id=call_id,status='unknown',note='Original submission or retirement still owns its call lease')


def _saved_observation(config, adapter, call_id, path, *, operation_context, verify_files):
    if not path.exists():return None
    value=json.loads(read(path));verify_observation(value,lambda item:Path(item['path']),
        interface=config['execution_interface'],context=operation_context,verify_files=verify_files)
    reconcile_verified_observation(config,adapter,call_id,value,operation_context=operation_context)
    return value


def reconcile_verified_observation(config, adapter, call_id, observation, *, operation_context=None):
    """Finish accounting and cleanup for the owner's already accepted terminal."""
    from . import execution_authority
    execution_authority.reconcile_resources(config,adapter,call_id,observation=observation,operation_context=operation_context)
    _cleanup_terminal_code_export(config,call_id,observation)


def collection_operation_seconds(config):
    """Use the original adapter's validated collection limit when declared."""
    return config.get('collection_seconds',config['max_seconds'])


def _collect_descriptors(adapter, call_id):
    try:
        return adapter.collect_original(call_id)
    except ValidationError as error:
        raise IntegrityError('Original collection produced an invalid file descriptor') from error


@_configuration_effect
def reconcile_saved_observation(config, adapter, call_id, *, operation_context=None):
    """Verify saved terminal controls and reconcile accounting and export cleanup.

    Missing observations remain missing; this operation never queries terminal
    status or collects and publishes terminal evidence.
    """
    from . import storage_policy as storage
    operation_context=storage.Deadline(collection_operation_seconds(config),operation_context)
    path=Records(config).directory(call_id)/'execution-observation.json'
    return _saved_observation(config,adapter,call_id,path,
        operation_context=operation_context,verify_files=False)


@_configuration_effect
def record_observation(config, adapter, call_id, *, collected=None, operation_context=None, status_details=None,
        submission_result=None):
    """Freeze one backend-verified terminal projection while executing its protocol.

    The adapter owns its native terminal evidence. In particular local adapters
    validate cleanup, transport and exit code in status_details/result. Scientific
    readers consume only this immutable projection and its retained originals.
    """
    from . import shared_originals, storage_policy as storage, experiment_client
    operation_context=storage.Deadline(collection_operation_seconds(config),operation_context)
    records=Records(config);directory=records.directory(call_id)
    storage_root=experiment_client.root_for_configuration(config,allow_standalone=True) or records.root
    inventory=storage.Inventory(config.get('storage_policy'),context=operation_context)
    retained={}
    path=directory/'execution-observation.json'
    saved=_saved_observation(config,adapter,call_id,path,
        operation_context=operation_context,verify_files=True)
    if saved is not None:
        records.live_status(call_id,saved.get('status','unknown'),public_result=saved.get('public_result'))
        return saved
    accepted=records.accepted(call_id)
    if accepted['interface']!=config['execution_interface']:
        raise IntegrityError('Observation interface differs from accepted execution')
    direct_local=(config['execution_interface'].get('executor')=='local_execution:command'
        and 'code_version' in accepted)
    external=external_for_accepted(directory,accepted)
    if external is None:return None
    details=adapter.status_details(call_id) if status_details is None else status_details
    if (details.get('call_id',call_id)!=call_id or details.get('external_run_id',external)!=external):
        raise IntegrityError('Execution status differs from its exact accepted original call')
    state=details.get('state')
    status=execution_status(state)
    records.live_status(call_id,status,accepted=accepted)
    completion=directory/'completed.json'
    if status not in {'known_success','known_failed'}:
        if submission_result is not None:
            # A provider may retain a partial completion even when cleanup or
            # outputs are unresolved. Preserve its evidence without sealing it.
            if status=='unknown' and completion.is_file():
                partial=adapter.result(call_id)
                if partial.get('status')=='unknown':
                    submission_result.update(partial)
            if not submission_result:
                submission_result.update(call_id=call_id,status=status,native_state=status,
                    note='Original execution is '+status+'; preserve its identity without resubmission.')
                submission_result.update({key:details[key] for key in ('accepted','note','returncode',
                    'public_error','timeout_seconds','terminal_reason','elapsed_seconds') if key in details})
        return None
    result=adapter.result(call_id)
    # Return the first collection diagnosis as well as successful results.
    # Repeating result() could start another transfer.
    if submission_result is not None:submission_result.update(result)
    if result.get('status')=='unknown' and not completion.exists() and not completion.is_symlink():return None
    completed=json.loads(read(directory/'completed.json'))
    if accepted.get('debug_probe') is True:
        _validate_probe_result(result)
        _validate_probe_result(completed)
    projected=(local_terminal_result(accepted,completed,json.loads(read(directory/'terminal.json')))
        if _local_transport_receipt(config['execution_interface'],completed) else completed)
    if (result!=projected or projected.get('status')!=status
            or any(completed.get(key)!=accepted.get(key) for key in ('call_id','scope','mechanism_binding'))):
        raise IntegrityError('Adapter terminal projection differs from accepted completion')
    if (state=='cancelled' or 'native_state' in completed) and completed.get('native_state')!=state:
        raise IntegrityError('Adapter completion must retain its native terminal state')
    proofs=result.get('proofs')
    if not isinstance(proofs,list) or not proofs:
        raise IntegrityError('Adapter terminal result requires bounded original proofs')
    for item in proofs:
        if any(proof(item['path'],context=operation_context).get(key)!=saved for key,saved in item.items()):raise IntegrityError('Adapter terminal original changed')
    def retain(item):
        from . import contracts as c
        source=c.regular(Path(item['path']));info=source.stat()
        key=(str(source),info.st_dev,info.st_ino,info.st_mtime_ns,item['size_bytes'])
        if key in retained:return dict(retained[key],source=item)
        original=proof(source,context=operation_context)
        if any(original[key]!=item[key] for key in ('size_bytes','file_stat') if key in item):
            raise IntegrityError('Execution observation original changed during collection')
        if direct_local and source.stat().st_mode & 0o777 != 0o400:
            raise IntegrityError('Local observation original has not been sealed by its stopped writer')
        retained[key]=original
        return dict(original,source=item)
    proofs=[retain(item) for item in proofs]
    outputs=[];names=set()
    if lifecycle_capabilities(adapter).collect:
        descriptors=_collect_descriptors(adapter,call_id) if collected is None else collected
        for descriptor in descriptors:
            if accepted.get('debug_probe') is True and not _probe_log_original(descriptor.local_path,directory):
                raise IntegrityError('Debug probes retain logs only; collected original is not stdout or stderr')
            inventory.entry();inventory.file(descriptor.size_bytes)
            name=Path(descriptor.name)
            if (name.is_absolute() or '..' in name.parts or not name.parts or name.as_posix()!=descriptor.name
                    or '\\' in descriptor.name or descriptor.name in names):
                raise IntegrityError('Collected observation requires distinct canonical names')
            names.add(descriptor.name)
            item=proof(descriptor.local_path,context=operation_context)
            if item['size_bytes']!=descriptor.size_bytes:
                raise IntegrityError('Collected observation original changed')
            outputs.append(dict(retain(item),name=descriptor.name,descriptor=descriptor.model_dump(mode='json')))
    value=dict(version=OBSERVATION_VERSION,call_id=call_id,scope=accepted['scope'],
        mechanism_binding=accepted.get('mechanism_binding'),interface=accepted['interface'],
        external_run_id=external,status=status,accepted=proof(directory/'accepted.json'),
        completed=proof(directory/'completed.json'),submission=proof(directory/'submission.json'),proofs=proofs,outputs=outputs)
    if 'native_state' in completed:value['native_state']=completed['native_state']
    if config['execution_interface'].get('terminal_evidence')=='local_process':
        value['native_terminal']=proof(directory/'terminal.json')
    # Validate the original terminal before any optional diagnostic or science
    # projection. Diagnostics share that original call's deadline and never replay.
    verify_observation(dict(value,public_result=dict(status=status,call_id=call_id),
        scientific_source=None,scientific_outputs=[]),lambda item:Path(item['path']),context=operation_context)
    from . import replay_check
    if accepted.get('debug_probe') is not True:
        replay_check.complete(config,adapter,call_id,value)
    source,source_version=_source_projection(config,accepted)
    value['scientific_source']=retain(source) if source is not None else None
    if source_version is not None:value['source_code_version']=source_version
    value['public_result']=_run_view(adapter.public_result(result))
    if accepted.get('debug_probe') is True:_validate_probe_result(value['public_result'])
    selected=scientific_outputs(config,value,adapter=adapter,include_logs=True,operation_context=operation_context,
        accepted=accepted,completed=completed)
    value['scientific_outputs']=[dict(retain(proof(item.local_path,context=operation_context)),
        name=item.name,descriptor=item.model_dump(mode='json')) for item in selected]
    value['public_result'].update(_registered_candidate_view(accepted,result,
        value['scientific_outputs'],status=status))
    verify_observation(value,lambda item:Path(item['path']),context=operation_context)
    if config['execution_interface'].get('executor')=='local_execution:command':
        failure=read_author_file_failure(status,value['scientific_outputs'])
        if failure is not None:
            value['public_result']['author_file_error']=dict(failure,source_attempt=(accepted.get('native_attempt') or {}).get('number'))
            _validate_author_file_failure(value,accepted)
    with records.lease('observation-'+call_id+'.lock'):
        if path.exists():
            if json.loads(read(path))!=value:raise IntegrityError('Frozen execution observation changed')
        else:write(path,value,root=storage_root,policy=config.get('storage_policy'),context=operation_context)
    records.live_status(call_id,status,accepted=accepted,public_result=value['public_result'])
    reconcile_verified_observation(config,adapter,call_id,value,operation_context=operation_context)
    return value


def dispatch_descriptor(config, payload, *, parent=None, new=False, change=None, mechanism=None, command_options=None,_source_script=None):
    if config.get('extract_probe_only') is True:
        raise UnsupportedExecution('Extraction consultations require the explicit exp run --probe CLI.')
    if config.get('review_probe_only') is True:
        raise UnsupportedExecution('Delivery review does not permit descriptor APIs; use exp run --probe.')
    from .protocol import require_scope
    require_scope(config.get('scope') if isinstance(config,dict) else None)
    from . import experiment_client
    return _dispatch_descriptor_operation(config,payload,parent=parent,new=new,change=change,mechanism=mechanism,
        command_options=command_options,_source_script=_source_script,
        client_facts=experiment_client.load_input_facts(config, _source_script or payload.local_path))


def _dispatch_descriptor_operation(config,payload,*,client_facts,parent=None,new=False,change=None,mechanism=None,command_options=None,_source_script=None,code_directory=None,debug_probe=False,review_probe_candidate=None):
    from .protocol import require_scope
    require_scope(config.get('scope'))
    from . import execution_authority, experiment_client, storage_policy as storage
    root=client_facts['root']
    with instance_owner.lease_for_configuration(config), storage.bind(root,config.get('storage_policy')):
        try:return _dispatch_descriptor(config,payload,parent=parent,new=new,change=change,mechanism=mechanism,
            command_options=command_options,_source_script=_source_script,code_directory=code_directory,
            debug_probe=debug_probe,review_probe_candidate=review_probe_candidate,client_facts=client_facts)
        except execution_authority.AuthorityRequired as error:return error.feedback
        except LocalPreparationCleanupError:
            return dict(status='known_not_started',accepted=False,error='local_cleanup_failed',
                note='Local temporary preparation could not be cleaned; this dispatch did not submit an execution.')
        except BlockingIOError:return dict(status='unknown',note='Original accepted execution still owns its lease')
        except ConcurrentExecution as error:return dict(status='unknown',
            note=_diagnostic(error,'Original execution is unresolved',config=config))


def _admission_conflict(config, expected_calls):
    """Only called for control admission failures before any new submission."""
    records=Records(config)
    changed=[path for path in records.calls() if path.name not in expected_calls]
    if changed:
        call_id=changed[-1].name
        try:
            _,adapter=original_adapter(config,call_id,'query')
            state=execution_status(adapter.status_details(call_id).get('state'))
        except (OSError,ConcurrentExecution):state='unknown'
        return dict(status=state,call_id=call_id,
            note='Another original execution was accepted; preserve and query this exact call.')
    return dict(status='known_not_started',accepted=False,
        note='Execution admission did not accept this dispatch; no new call was submitted.')


def _dispatch_descriptor(config, payload, *, client_facts, parent=None,new=False,change=None,mechanism=None,command_options=None,_source_script=None,code_directory=None,debug_probe=False,review_probe_candidate=None):
    from . import contracts as c, experiment_client
    records=Records(config)
    with ExitStack() as originals:
        try:originals.enter_context(c.record_writer(records.root,blocking=False))
        except BlockingIOError:
            return dict(status='known_not_started',accepted=False,
                note='Managed execution records are busy; this dispatch did not prepare or accept a call.')
        instance=client_facts['root']
        if instance is not None:
            from . import shared_input_views
            shared_input_views.dynamic_root(instance,c.workspace(instance,config['scope']['step']),'retained-experiments')
        original=_original_dispatch_state(config,payload,parent=parent,new=new,change=change,command_options=command_options,
            debug_probe_job=client_facts['job'] if debug_probe else None)
    if isinstance(original,dict):return original
    adapter,capabilities,expected_calls=original
    # Queue without the record writer, node lock, acceptance lock or experiment
    # timer. Preparation below rechecks the inventory and live authority.
    with ExitStack() as dispatch:
        reserve=getattr(adapter,'reserve_execution',None)
        identity=None
        if reserve is not None:
            identity=_new_call_identity(expected_calls,debug_probe)
            refusal=dispatch.enter_context(reserve(instance,identity[0],**(_ADMISSION_WINDOW.get() or {})))
            if refusal is not None:return refusal
        with ExitStack() as preparation:
            try:
                preparation.enter_context(c.record_writer(records.root,blocking=False))
                preparation.enter_context(records._preparation_lease())
            except BlockingIOError:
                return dict(status='known_not_started',accepted=False,
                    note='Managed execution records are busy; this dispatch did not prepare or accept a call.')
            prepared=_prepare_descriptor(config,payload,adapter,records,expected_calls,
                parent=parent,new=new,change=change,mechanism=mechanism,command_options=command_options,
                _source_script=_source_script,code_directory=code_directory,debug_probe=debug_probe,
                review_probe_candidate=review_probe_candidate,client_facts=client_facts,reserved_identity=identity)
        if isinstance(prepared,dict):return prepared
        with c.record_writer(records.root):
            if prepared is None:return _admission_conflict(config,expected_calls)
            descriptor,accepted=prepared
            return _submit_descriptor(config,adapter,capabilities,descriptor,accepted)


def _original_dispatch_state(config, payload, *, parent=None, new=False, change=None, command_options=None,debug_probe_job=None):
    from .protocol import require_scope
    require_scope(config.get('scope'))
    _require_new_execution(config,debug_probe_job=debug_probe_job)
    repair=config.get('engineering_repair')
    if repair is not None and (parent!=repair['candidate_id'] or new or not change or Records(config).calls()):
        raise ValueError('Engineering repair allows one exact parent candidate call with a declared change')
    adapter = load(config)
    if debug_probe_job is not None and not _supports_debug_probe(adapter):
        raise UnsupportedExecution('The selected executor does not support --probe.')
    if config.get('review_probe_only') is True and not _supports_review_probe(adapter):
        raise UnsupportedExecution('The selected executor does not support delivery review --probe.')
    if config.get('extract_probe_only') is True and not _supports_extract_probe(adapter):
        raise UnsupportedExecution('The selected executor does not support extraction --probe.')
    if command_options is not None and 'timeout_seconds' in command_options:
        timeout=command_options['timeout_seconds']
        if type(timeout) is not int or timeout<=0:
            raise CommandOptionsError('--timeout-seconds requires a positive integer.')
        if not _supports_execution_timeout(adapter):
            raise CommandOptionsError('Selected executor does not support --timeout-seconds; read exp capabilities.')
    capabilities = lifecycle_capabilities(adapter)
    if not capabilities.atomic_admission:
        raise UnsupportedExecution('Implementation does not support managed admission')
    records = Records(config)
    before=records.calls()
    # A new explicit run owns a new call. Prior uncertainty remains attached
    # to its original identity; it neither replays that call nor freezes this one.
    expected_calls=[path.name for path in before]
    return adapter,capabilities,expected_calls


def _local_metadata(adapter,descriptor,**options):
    from . import experiments as common
    try:return adapter.acceptance_metadata(descriptor,**options)
    except FileNotFoundError as error:
        raise CallerError('A selected Local experiment input is missing; select existing ordinary inputs before running.') from error
    except ValueError as error:
        if isinstance(error,(IntegrityError,common.IntegrityError)):raise
        raise CallerError(str(error)) from error


def _effect_free_preparation(adapter):
    """Use the declaration that governs this adapter's actual prepare method."""
    for owner in type(adapter).__mro__:
        members = vars(owner)
        if 'prepare' in members or 'prepare_has_external_effects' in members:
            return members.get('prepare_has_external_effects') is False
    return False


def _new_call_identity(expected_calls,debug_probe):
    prefix='probe-' if debug_probe else ''
    paths=[Path(name) for name in expected_calls if name.startswith('probe-')==debug_probe]
    ordinal=_next_call_ordinal(paths,prefix+r'(\d+)-')
    return f'{prefix}{ordinal:04d}-{uuid.uuid4().hex}',ordinal


def _prepare_descriptor(config, payload, adapter, records, expected_calls, *, client_facts, parent=None,new=False,change=None,mechanism=None,command_options=None,_source_script=None,code_directory=None,debug_probe=False,review_probe_candidate=None,reserved_identity=None):
    from . import code_versions, experiment_client, preparation_recovery, experiments as common, storage_policy as storage
    extract_probe=config.get('extract_probe_only') is True
    if debug_probe:
        command_options=_probe_options(parent=parent,new=new,change=change,mechanism=mechanism,
            code_directory=code_directory,command_options=command_options,review_probe=(review_probe_candidate is not None))
        if not _supports_debug_probe(adapter):
            raise UnsupportedExecution('The selected executor does not support --probe.')
    if config.get('review_probe_only') is True:
        if not debug_probe or review_probe_candidate is None or not _supports_review_probe(adapter):
            raise UnsupportedExecution('Delivery review requires --probe with an exact frozen --candidate.')
    elif review_probe_candidate is not None:
        raise CallerError('--candidate is available only for delivery review --probe.')
    if extract_probe and (not debug_probe or review_probe_candidate is not None or not _supports_extract_probe(adapter)):
        raise UnsupportedExecution('Extraction consultations require --probe without --candidate.')
    instance=client_facts['root']
    if [path.name for path in records.calls()]!=expected_calls:return None
    logical=Path(_source_script or payload.local_path).absolute()
    selection=(experiment_client._observe_code_selection(config,logical,resolved=payload.local_path,
        experiment_directory=(command_options or {}).get('experiment_directory'),code_directory=code_directory,
        debug_probe=debug_probe,facts=client_facts)
        if instance is not None and (config.get('scope',{}).get('role')=='W' or _restricted_probe_client(config)) else None)
    if debug_probe and (selection is None or selection['selection']!='file'):
        if extract_probe:raise CallerError('--probe requires one new ordinary script inside this task’s code/.')
        raise CallerError('--probe requires one new ordinary script inside current-W code/.')
    if (selection is not None and selection['selection']=='directory'
            and not experiment_client.supports_frozen_code_directory(config['execution_interface'])):
        raise UnsupportedExecution('Selected executor does not declare frozen code directory inputs; select a supported executor or a self-contained input.')
    _require_new_execution(config,debug_probe_job=client_facts['job'] if debug_probe else None)
    from .local_experiments import LocalExecution
    local_preparation=(type(adapter) is LocalExecution
        and config['execution_interface']['executor']=='local_execution:command')
    local_prepare_only=local_preparation or _effect_free_preparation(adapter)
    preflight=adapter.validate_request(parent=parent,new=new,change=change,command_options=command_options,
        frozen_code=selection is not None,project=(client_facts.get('job') or {}).get('project'))
    validate_payload=getattr(adapter,'validate_payload',None)
    if callable(validate_payload):
        validate_payload(payload)
    preflight_review={}
    try:binding=records.preflight(expected_calls=expected_calls,mechanism=mechanism,review_facts=preflight_review,
        defer_declaration=True,debug_probe=debug_probe)
    except (ReviewRequired,breadth.OpportunityRequired) as error:_raise_admission_refusal(error)
    except ConcurrentExecution:return None
    from . import worker_research
    if binding is not None and not worker_research.enabled(config):mechanism=binding['mechanism_ref']
    if local_preparation:
        from . import worker_execution_bridge
        try:worker_execution_bridge.local_process_available()
        except (UnsupportedExecution,common.UnsupportedExecution) as error:
            return dict(status='known_not_started',accepted=False,error='unsupported_execution',
                note=_diagnostic(error,'Managed Local launch is unsupported',config=config,detail=True))
    operation_context=storage.Deadline(config['max_seconds'])
    call_id,sci_ordinal=reserved_identity or _new_call_identity(expected_calls,debug_probe)
    if not debug_probe and config.get('host_execution_authority') is not None:
        from . import execution_authority
        try:call_id=execution_authority.host_services(config).call_identity(payload,sci_ordinal,
            binding if worker_research.enabled(config) else
            binding['mechanism_ref'] if binding is not None else mechanism)
        except breadth.OpportunityRequired as error:_raise_admission_refusal(error)
        if not local_prepare_only:
            records.commit_pending_declaration(context=operation_context)
    descriptor = payload.model_copy(update={'name':call_id})
    options = dict(command_options=command_options) if command_options is not None else {}
    # Legacy direct Local input selection is host-owned and effect-free. New W
    # code reaches every adapter through its exact Git export first.
    local_metadata=(_local_metadata(adapter,descriptor,parent=parent,new=new,change=change,preflight=preflight,**options)
        if local_preparation and selection is None else None)
    code_version=None;preparation_started=False;published=False
    try:
        if selection is not None:
            try:
                logical=selection['code_root']/selection['entry']
                descriptor=descriptor.model_copy(update={'local_path':str(logical)})
                if proof(descriptor.local_path,context=operation_context)['size_bytes']!=descriptor.size_bytes:
                    raise IntegrityError('Selected code changed before capture')
                code_version=code_versions.capture(instance,step=config['scope']['step'],call_id=call_id,
                    **selection,context=operation_context)
                tree=code_versions.materialize(instance,step=config['scope']['step'],call_id=call_id,
                    code_version=code_version,context=operation_context)
                original=proof(tree/code_version['entry'],context=operation_context)
                descriptor=descriptor.model_copy(update=dict(local_path=original['path'],size_bytes=original['size_bytes']))
            except (OSError,ValueError,storage.StorageQuotaExceeded) as error:
                raise CommandOptionsError('Selected code could not be fixed before preparation; check the dedicated code scope, supported file types and capture limits.') from error
            if local_preparation:
                if (command_options or {}).get('experiment_directory') is not None:
                    adapter.prepare_runtime_directory(command_options['experiment_directory'],logical,client_facts=client_facts)
                local_metadata=_local_metadata(adapter,descriptor,parent=parent,new=new,change=change,
                    command_options=dict(command_options or {},source_script=str(logical)),
                    _code_version=dict(code_version),client_facts=client_facts,preflight=preflight)
        if not local_prepare_only:
            records.commit_pending_declaration(context=operation_context)
            ctx=_SUBMISSION_LEDGER_CONTEXT.get()
            if ctx is not None:
                ctx.bind_call(call_id)
        preparation_started=True
        probe_preparation = dict(debug_probe=True,extract_probe=True) if extract_probe else {}
        prepared = adapter.prepare(descriptor, preparation_profile='research_loop.v1', exchange_directory=records.root,
            **probe_preparation)
        if local_preparation:
            metadata=local_metadata
        else:
            metadata=adapter.acceptance_metadata(prepared,parent=parent,new=new,change=change,preflight=preflight,**options)
        metadata=dict(metadata)
        if 'execution_research_deadline' in metadata:
            raise IntegrityError('Adapters cannot supply host-owned research execution deadlines')
        if 'timeout_seconds' in (command_options or {}) and (metadata.get('timeout_seconds')!=command_options['timeout_seconds']
                or debug_probe and type(metadata.get('timeout_seconds')) is not int):
            raise IntegrityError('Executor did not retain the exact requested execution timeout')
        if 'result_declaration' in (command_options or {}) and metadata.get('result_declaration')!=command_options['result_declaration']:
            raise IntegrityError('Executor did not retain the exact requested result declaration')
        if 'code_version' in metadata:
            raise IntegrityError('Adapters cannot supply host-owned code versions')
        if 'base_identity' in metadata:
            raise IntegrityError('Adapters cannot supply host-owned project identity')
        if instance is not None:
            job=client_facts['job']
            if job.get('project') is not None:metadata['base_identity']=dict(job['project']['base_identity'])
        if code_version is not None:
            metadata['code_version']=dict(code_version)
            metadata['source_script']=str(logical)
            if 'command' in metadata and 'script_index' in metadata:
                metadata['command'][metadata['script_index']]=str(logical)
            metadata.setdefault('snapshot_files',[])
            for key in ('entry','source_reference','source_input'):metadata.pop(key,None)
        elif _source_script is not None:
            metadata['source_script']=_source_script
            if not local_preparation and 'command' in metadata and 'script_index' in metadata:
                metadata['command'][metadata['script_index']]=_source_script
        source_contracts=[item for item in adapter.capabilities() if item.key==INPUT_SOURCES_KEY]
        if len(source_contracts)>1:raise IntegrityError('Ambiguous managed input source declaration')
        if source_contracts:
            from . import execution_inputs
            item=source_contracts[0]
            actual=[row for row in _public_capabilities(adapter) if row['key']==INPUT_SOURCES_KEY]
            frozen=[row for row in config['execution_interface'].get('public_capabilities',[]) if row['key']==INPUT_SOURCES_KEY]
            if frozen!=actual:raise IntegrityError('Managed input source capability differs from frozen interface')
            local_contract = (item.schema_id==INPUT_SOURCES_SCHEMA and item.content==encoded(INPUT_SOURCES_CONTRACT))
            exact_contract = (item.schema_id==execution_inputs.SOURCE_SCHEMA and item.content==encoded(execution_inputs.SOURCE_CONTRACT))
            if (item.kind=='source_provenance' and (local_contract or exact_contract)
                    and item.payload_schema_version==1 and item.media_type=='application/json'):
                method=getattr(adapter,'input_sources',None)
                metadata['input_sources']=dict(contract=dict(key=item.key,kind=item.kind,schema_id=item.schema_id,
                    payload_schema_version=item.payload_schema_version,media_type=item.media_type,
                    content=item.content.decode('utf-8'),size_bytes=len(item.content)),
                    view=method(prepared,metadata) if callable(method) else None)
        if {'debug_probe','review_probe_candidate','extract_probe'}.intersection(metadata):
            raise IntegrityError('Adapters cannot set the host-owned debug probe flag')
        if debug_probe:
            _validate_probe_result(metadata)
            metadata['debug_probe'] = True
            if review_probe_candidate is not None:metadata['review_probe_candidate']=dict(review_probe_candidate)
            if extract_probe:metadata['extract_probe']=True
        else:
            from . import replay_check
            metadata['engineering_check'] = replay_check.acceptance(config, adapter)
        if (metadata.get('code_version')!=code_version
                or code_version is None and 'code_version' in metadata):
            raise IntegrityError('Adapters cannot change host-owned code versions')
        try:
            accepted = records._accept(prepared, metadata, config['execution_interface'],client_facts=client_facts,
                expected_calls=expected_calls,mechanism=mechanism,operation_context=operation_context,
                preflight_binding=binding if worker_research.enabled(config) else None,
                preflight_review=preflight_review,
                _local_preparation=local_prepare_only)
        except _AdmissionEnded as error:
            return dict(status='known_not_started', accepted=False, error='experiment_admission', note=str(error))
        except (ReviewRequired,breadth.OpportunityRequired,ConcurrentExecution) as error:
            if local_prepare_only:
                if isinstance(error,ConcurrentExecution):return None
                _raise_admission_refusal(error)
            # prepare may already have affected an external implementation. Local
            # snapshot removal cannot establish that the original preparation ended.
            if instance is not None:
                pending=[row for row in preparation_recovery.retained_preparations(instance,records.root,
                    context=storage.Deadline(65)) if row['call_id']==call_id and not row['resolved']]
                if pending:
                    return dict(status='unknown',call_id=call_id,
                        note='Original host preparation preceded admission refusal and remains unresolved; preserve this exact call without a new preparation or submission.')
            return dict(status='unknown',
                note='Execution preparation preceded admission refusal and may have external effects; preserve the original preparation without a new preparation or submission.')
        published=True
        return prepared,accepted
    finally:
        if code_version is not None and not published and (not preparation_started or local_prepare_only):
            try:code_versions.cleanup_export(instance,step=config['scope']['step'],call_id=call_id,
                context=storage.Deadline(65))
            except (OSError,ValueError) as error:
                raise LocalPreparationCleanupError('Unsubmitted code export cleanup failed before execution') from error


def _retained_observation(config,call_id):
    """Read and verify an existing terminal original without contacting its provider."""
    original=original_configuration(config,call_id)
    directory=Records(original).directory(call_id)
    path=directory/'execution-observation.json'
    if not path.exists() and not path.is_symlink():return None
    observed=json.loads(read(path))
    verify_observation(observed,lambda item:Path(item['path']),interface=original['execution_interface'])
    if (observed.get('call_id')!=call_id or observed.get('scope')!=original['scope']
            or observed.get('accepted',{}).get('path')!=str(directory/'accepted.json')):
        raise IntegrityError('Retained observation differs from its exact accepted call')
    return observed


def _accepted_failure(config,call_id,error,operation,*,operation_started=True):
    """Separate this operation's refusal from the accepted original execution."""
    from . import experiments as common, feedback
    integrity=isinstance(error,(IntegrityError,common.IntegrityError,feedback.history.ObserverIntegrityError))
    unsupported=isinstance(error,(UnsupportedExecution,common.UnsupportedExecution))
    review=isinstance(error,(ReviewRequired,common.ReviewRequired,breadth.OpportunityRequired))
    category=('IntegrityError' if integrity else 'UnsupportedExecution' if unsupported else
        'ConcurrentExecution' if isinstance(error,(ConcurrentExecution,common.ConcurrentExecution)) else
        'ReviewRequired' if review else 'TimeoutError' if isinstance(error,TimeoutError) else
        'OSError' if isinstance(error,OSError) else 'provider_error' if operation_started else 'preflight_error')
    # errno is host-defined; provider messages, destinations and exception class
    # names are not public diagnostics. Retain their complete chain privately.
    if isinstance(error,OSError) and type(error.errno) is int and error.errno in errno.errorcode:
        category+=f' ({errno.errorcode[error.errno]}: {os.strerror(error.errno)})'
    diagnostic=_diagnostic(error,f'{operation} failed',config=config)
    status='integrity_error' if integrity else ('review_required' if review else 'unavailable') if not operation_started else 'unknown'
    result=dict(status=status,accepted=True,call_id=call_id,
        public_error=dict(code=type(error).__name__,diagnostic=diagnostic))
    if status=='integrity_error':
        result['note']=f'{operation} failed its original integrity check ({category}). Preserve this exact call and originals; report the integrity failure. Do not repair host originals or resubmit.'
    elif status in {'unavailable','review_required'}:
        result['note']=f'{operation} was not performed ({category}); local preflight or interface loading did not complete, including any required capability or permission checks. Preserve this accepted call; consume its verified retained terminal result if available, otherwise report the current operation obstacle without resubmission.'
    else:
        result['note']=f'{operation} failed ({category}); the operation response is unknown. Preserve this exact accepted call; use same-call lookup or reconciliation if supported, otherwise report the unresolved obstacle. Never resubmit.'
    if not integrity:
        try:observed=_retained_observation(config,call_id)
        except (OSError,ValueError,KeyError,TypeError) as failure:
            _diagnostic(failure,'Retained execution observation cannot be verified',config=config)
            return _accepted_failure(config,call_id,IntegrityError('Retained execution observation cannot be verified'),operation)
        if observed is not None:result['state']=observed['status']
    return result


def _submit_descriptor(config, adapter, capabilities, prepared, accepted):
    records=Records(config);call_id=accepted['call_id'];operation='accepted input verification'
    try:
        verify_scientific_inputs(accepted,config=config)
        if 'code_version' in accepted:
            from . import code_versions, experiment_client, storage_policy as storage, worker_execution_bridge
            root=experiment_client.root_for_configuration(config)
            if _code_export_entry(root,accepted) is not None:
                context=storage.Deadline(config['max_seconds'],upstream=worker_execution_bridge.operation_context())
                try:code_versions.materialize(root,step=config['scope']['step'],call_id=call_id,
                    code_version=accepted['code_version'],context=context)
                except (OSError,ValueError) as error:
                    raise IntegrityError('Accepted prepared code export differs from its original pin') from error
            try:current=proof(accepted['script']['path'])
            except (OSError,ValueError) as error:
                raise IntegrityError('Accepted prepared execution original changed or is unavailable') from error
            if current!=accepted['script']:
                raise IntegrityError('Accepted prepared execution original changed or is unavailable')
        operation='submission'
        adapter.dispatch_lease(accepted)
        external_id,state=adapter.submit(prepared)
        records.bind_external(call_id,external_id,state,_after_submit=True)
        from . import experiment_client
        if experiment_client.supports_same_turn_wait(config['execution_interface']):
            # Publish the recoverable original handle before querying terminal
            # evidence or transferring even an already-finished call's outputs.
            return dict(call_id=call_id,status='submitted',
                note=' '.join(item for item in ('Original submission receipt is bound. Query this same call for its current state; terminal results require verified collection. Never resubmit.',accepted.get('note')) if item))
        operation='terminal observation or collection'
        # Use one observation for the reply. A later query could publish
        # a terminal receipt while returning an earlier pending diagnosis.
        result={}
        observed=record_observation(config,adapter,call_id,submission_result=result)
        operation='result'
        if not result:
            result=json.loads(read(observed['completed']['path'])) if observed is not None else adapter.result(call_id)
        if result.get('call_id') not in (None,call_id):
            raise IntegrityError('Execution response differs from its exact accepted original call')
        if observed is not None and result.get('status')!=observed['status']:
            result=dict(result,status=observed['status'],
                public_error=observed.get('public_result',{}).get('public_error'))
    except Exception as error:
        return _accepted_failure(config,call_id,error,operation)
    if accepted.get('note'):
        result=dict(result,note=' '.join(item for item in (result.get('note'),accepted['note']) if item))
    return result


@_configuration_effect
def progress(config):
    adapter = load(config)
    if not lifecycle_capabilities(adapter).query:
        raise UnsupportedExecution('Execution query unavailable')
    rows = []
    counts = dict.fromkeys(('accepted', 'submitted', 'queued', 'running', 'cancelling', 'known_success', 'known_failed', 'not_submitted', 'unknown'), 0)
    for path in Records(config).scientific_calls():
        if retirement(original_configuration(config,path.name),path.name,verify_files=False) is not None:
            counts['not_submitted']+=1
            rows.append(dict(call_id=path.name,status='not_submitted',candidate_id=None))
            continue
        binding=None;accepted=None
        try:
            _,prior=original_adapter(config,path.name,'query')
            details = prior.status_details(path.name)
            accepted=Records(config).accepted(path.name)
            binding=accepted.get('mechanism_binding')
        except (FileNotFoundError,json.JSONDecodeError,UnicodeDecodeError) as error:
            note=_diagnostic(error,'Original execution progress metadata could not be read',config=config,detail=True)
            details=dict(state='unknown',public_error=dict(code=type(error).__name__,diagnostic=note))
        except IntegrityError:
            raise
        except (OSError,KeyError,TypeError,AttributeError,RecursionError) as error:
            raise IntegrityError('Published execution metadata is malformed or unavailable') from error
        state = execution_status(details.get('state'))
        Records(config).live_status(path.name,state,accepted=accepted)
        counts[state] += 1
        rows.append(dict(call_id=path.name, **(dict(mechanism_ref=binding['mechanism_ref']) if binding else {}), status=state, candidate_id=details.get('candidate_id'),
            evaluation_key=details.get('evaluation_key'), metric=details.get('metric'), direction=details.get('direction'),
            wall_seconds=details.get('wall_seconds'), parent_candidate=details.get('parent_candidate'),
            **(dict(native_state='cancelled') if details.get('state')=='cancelled' else {}),
            **(dict(public_error=details['public_error']) if isinstance(details.get('public_error'),dict) else {}),
            **(dict(returncode=details['returncode'],result=_run_view(details['result'])) if details.get('result') is not None else {})))
    return dict(version=1, calls=rows[-16:], counts=counts, omitted_count=max(0, len(rows)-16),
        coverage='partial' if counts['unknown'] else 'complete', observed_at=time.time())


def compile_implementation(config, adapter, source, aliases, output):
    """Optional registered authoring; this does not dispatch or grant execution."""
    from . import experiment_client
    return _compile_implementation(config,adapter,source,aliases,output,
        client_facts=experiment_client.load_client_facts(config))


@_configuration_effect
def _compile_implementation(config,adapter,source,aliases,output,*,client_facts):
    _require_new_execution(config)
    capabilities = [item for item in _public_capabilities(adapter) if item['key'] == 'implementation_authoring']
    if (len(capabilities) != 1 or capabilities[0] not in config['execution_interface'].get('public_capabilities', [])
            or not callable(getattr(adapter, 'compile_implementation', None))):
        raise UnsupportedExecution('Selected implementation does not declare optional scientific compilation')
    if not isinstance(aliases, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in aliases.items()):
        raise CallerError('Scientific file choices must map slot names to exact bound input aliases')
    from . import contracts as c,experiment_client
    if '\0' in os.fspath(source) or '\0' in os.fspath(output):
        raise CallerError('Compile implementation and output paths cannot contain NUL bytes.')
    source=(experiment_client._observe_code_path(source,facts=client_facts)
        if client_facts['root'] is not None and config.get('scope',{}).get('role')=='W' else Path(source).absolute())
    experiment_client._observe_input_reference(config,source,facts=client_facts)
    if config.get('worker_view_version')!=1:return adapter.compile_implementation(source, aliases, output)
    root,work=client_facts['root'],client_facts['work']
    if root is None:experiment_client.root_for_configuration(config)
    output=Path(output).absolute()
    ctx=_SUBMISSION_LEDGER_CONTEXT.get()
    managed_compile=ctx is not None and root is not None and config.get('scope',{}).get('role')=='W'
    if output.resolve()!=output or not output.is_relative_to(work/'artifacts') or output.exists():
        raise CallerError('Choose a new scientific implementation output under this task artifacts; the selected output already exists or is outside artifacts/.')
    if (root is not None and config.get('scope',{}).get('role')=='W'
            and any(part.casefold()==c.COMPILE_STAGING_DIRECTORY for part in output.relative_to(work/'artifacts').parts)):
        raise CallerError('Choose a scientific implementation output outside the reserved compile staging directory.')
    staging_dir=output.parent/c.COMPILE_STAGING_DIRECTORY
    if managed_compile and os.path.lexists(staging_dir) and (
            staging_dir.is_symlink() or not staging_dir.is_dir() or staging_dir.name not in os.listdir(output.parent)):
        raise CallerError('The reserved compile staging path must be an ordinary directory with its exact name.')
    private=Path(config['record_dir']).parent/'implementations'
    private.mkdir(parents=True,exist_ok=True)
    entries=list(private.iterdir())
    if any(path.resolve()!=path or not path.is_dir() or re.fullmatch(r'I[0-9]{3,}',path.name) is None for path in entries):
        raise IntegrityError('Compiled implementation namespace changed')
    reference=f'I{len(entries)+1:03d}';directory=private/reference;directory.mkdir()
    package=directory/'package.json'
    result=adapter.compile_implementation(source,aliases,package)
    if result.get('status')!='compiled' or Path(result.get('path',''))!=package:
        raise IntegrityError('Compiler did not retain the exact private implementation')
    original=proof(package)
    client=dict(worker_implementation_version=1,implementation_ref=reference)
    c.write(directory/'client.json',dict(client=client,public_path=str(output),package=original))
    (directory/'client.json').chmod(0o400)
    receipt=directory/'publication.json'
    public_result=dict(status='compiled',path=str(output.relative_to(work)),qualification=result.get('qualification'))
    if not managed_compile:
        c.write(output,client);output.chmod(0o400)
        c.write(receipt,dict(package=original,client=proof(directory/'client.json'),public=proof(output)))
        receipt.chmod(0o400)
        if ctx is not None:
            ctx.record_receipt('compile',dict(kind='compile',path=str(receipt),proof=proof(receipt),response=public_result))
        return public_result
    from . import atomic_files
    import tempfile
    output.parent.mkdir(parents=True,exist_ok=True)
    staging_dir.mkdir(mode=0o700,exist_ok=True)
    if staging_dir.resolve()!=staging_dir or not staging_dir.is_dir():
        raise IntegrityError('Compiled staging namespace changed')
    descriptor,name=tempfile.mkstemp(prefix='.stub-',dir=staging_dir)
    staged=Path(name)
    recording_intent = False
    try:
        raw=encoded(client)
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(raw);stream.flush();os.fchmod(stream.fileno(),0o400);os.fsync(stream.fileno())
        atomic_files._sync_directory(staging_dir)
        atomic_files._sync_directory(output.parent)
        for original_path in (package,directory/'client.json'):
            with original_path.open('rb') as stream:os.fsync(stream.fileno())
        atomic_files._sync_directory(directory)
        atomic_files._sync_directory(private)
        atomic_files._sync_directory(private.parent)
        public={**proof(staged),'path':str(output),'sha256':hashlib.sha256(raw).hexdigest()}
        result_ref=dict(kind='compile',path=str(receipt),response=public_result,source=str(source),
            aliases=dict(aliases),configuration_sha256=hashlib.sha256(encoded(config)).hexdigest(),
            scope=dict(config['scope']),record_dir=config['record_dir'],
            package=_compiled_publication_proof(package),client=_compiled_publication_proof(directory/'client.json'),
            public=public)
        row=dict(command='compile',state='staged',source_path=str(source),destination_path=str(output),
            staged_path=str(staged),staged_file_identity=list(public['file_stat']),
            expected_sha256=public['sha256'],result_ref=result_ref)
        # An interrupted ledger call may have committed before it reported back.
        recording_intent = True
        ctx.record_staged_publication(**{key:row[key] for key in ('source_path','destination_path',
            'staged_path','staged_file_identity','expected_sha256','result_ref')})
        _recover_compiled_publication(config,row)
        ctx.record_receipt('compile',result_ref)
    finally:
        if not recording_intent:
            staged.unlink(missing_ok=True)
    return public_result


class CallerError(ValueError):
    """A rejected public invocation, before an accepted execution exists."""
    def __init__(self,note,*,error='invalid_arguments'):
        super().__init__(note);self.error=error


class _CallerArgumentParser(argparse.ArgumentParser):
    def error(self,message):
        # argparse may embed user paths/values in message; expose declared usage
        # only, never control paths or a checksum provided as an invalid value.
        raise CallerError(f'Check required options with {self.prog} --help. Use the assigned task science files.')


def caller_feedback(error):
    return dict(status='caller_error',accepted=False,error=error.error,note=str(error))


RESEARCH_FILE_HELP = 'Research JSON file path such as work/research.json. See exp help run or exp help research-declare for the format'


def research_file_argument(value):
    """Reject inline declarations before treating the argument as a file path."""
    text=os.fspath(value)
    if text.lstrip().startswith(('{','[','"')):
        raise CallerError('The --research argument requires a JSON file path, not inline JSON. '
            'Write the JSON to a task workspace file first, then use --research work/research.json.',
            error='research_file_required')
    return Path(value)


class _ResearchFileArgument(argparse.Action):
    def __call__(self,parser,namespace,value,option_string=None):
        # argparse's type conversion wraps ValueError (including CallerError)
        # and would discard the concrete file-writing correction above.
        setattr(namespace,self.dest,research_file_argument(value))


def _research_path_error(error):
    """Classify an invalid author-selected path without masking original failures."""
    if error.errno!=errno.ENAMETOOLONG:raise error
    raise CallerError('The --research file path is too long. Write the JSON to an ordinary '
        'task workspace file first, then use --research work/research.json.',
        error='research_file_required') from None


def _research_input_reference(config,path,*,facts):
    from . import experiment_client
    try:return experiment_client._observe_input_reference(config,path,facts=facts)
    except OSError as error:
        # Bound-original failures are already IntegrityError at the input owner.
        # Only an unbound author path can reach this argument correction.
        _research_path_error(error)


def _positive_timeout_seconds(value):
    if re.fullmatch(r'[0-9]+',value) is None:
        raise argparse.ArgumentTypeError('--timeout-seconds requires a positive integer')
    try:seconds=int(value)
    except ValueError:
        raise argparse.ArgumentTypeError('--timeout-seconds requires a positive integer') from None
    if seconds<=0:raise argparse.ArgumentTypeError('--timeout-seconds requires a positive integer')
    return seconds


def _check_artifact_declaration_path(name, *, option='--register', retained=False):
    if not isinstance(name,str) or not name:
        raise ValueError(f'{option} requires an artifacts/<path> relative POSIX path.')
    path=PurePosixPath(name)
    try:
        safe=('\0' not in name and '\\' not in name and not path.is_absolute()
            and '..' not in path.parts and path.as_posix()==name and len(path.parts)>=2
            and path.parts[0]=='artifacts' and len(name.encode('utf-8'))<=4096
            and all(len(part.encode('utf-8'))<=255 for part in path.parts))
        if safe and not retained:validate_relative_file_name(name.removeprefix('artifacts/'))
    except ValueError:
        safe=False
    if not safe or PurePosixPath(*path.parts[1:]).as_posix()=='result.json':
        raise ValueError(f'{option} requires a canonical artifacts/<path> file path (excluding artifacts/result.json).')
    return name


def validate_result_declaration(value, *, retained=False):
    if (not isinstance(value,dict) or set(value)-{'version','metrics','metric_sources','outputs','candidates'}
            or type(value.get('version')) is not int or value['version']!=1
            or not isinstance(value.get('metrics'),list) or not isinstance(value.get('outputs'),list)):
        raise ValueError('CLI result declaration requires version=1, metrics and outputs lists.')
    metric_names=set()
    for item in value['metrics']:
        if (not isinstance(item,dict) or set(item)!={'name','value'}
                or not isinstance(item.get('name'),str) or not item['name'].strip()
                or item['name'] in metric_names
                or type(item.get('value')) not in (int,float) or not math.isfinite(item['value'])):
            raise ValueError('CLI result declaration metrics require unique nonempty names and finite numeric values.')
        metric_names.add(item['name'])
    if (metric_names and not retained) or 'metric_sources' in value:
        sources=value.get('metric_sources')
        if (not isinstance(sources,list) or len(sources)!=len(metric_names)
                or any(not isinstance(item,dict) or set(item)!={'name','source'}
                    or not isinstance(item.get('name'),str) or item['name'] not in metric_names
                    or item.get('source')!='cli_declared' for item in sources)
                or len({item['name'] for item in sources})!=len(sources)):
            raise ValueError('CLI metric sources must identify each static declared metric exactly once.')
    output_paths=[]
    output_set=set()
    for item in value['outputs']:
        if not isinstance(item,dict) or set(item)!={'path'}:
            raise ValueError('CLI result declaration outputs require path objects.')
        path=_check_artifact_declaration_path(item.get('path'),option='--retain',retained=retained)
        relative=PurePosixPath(*PurePosixPath(path).parts[1:])
        if path in output_set or any(relative.is_relative_to(other) or other.is_relative_to(relative) for other in output_paths):
            raise ValueError('CLI result declaration outputs must be unique and non-overlapping.')
        output_set.add(path);output_paths.append(relative)
    if 'candidates' in value:
        if not isinstance(value['candidates'],list):
            raise ValueError('CLI result declaration candidates must be a list.')
        cand_set=set()
        for item in value['candidates']:
            if (not isinstance(item,dict) or set(item)-{'artifact','label','metric'} or 'artifact' not in item
                    or any(key in item and (not isinstance(item[key],str) or not item[key].strip())
                        for key in ('label','metric'))):
                raise ValueError('CLI result declaration candidates require artifact paths and optional nonempty labels or metric names.')
            if item.get('metric') in metric_names:
                raise ValueError('Candidate metric must select an observed result metric, never a static CLI --metric declaration.')
            artifact=_check_artifact_declaration_path(item['artifact'],option='--register',retained=retained)
            if artifact in cand_set or artifact not in output_set:
                raise ValueError('CLI result declaration candidates must uniquely reference declared outputs.')
            cand_set.add(artifact)
    return value


def _parse_cli_metric(raw):
    if not isinstance(raw,str) or '=' not in raw:
        raise CallerError('--metric requires NAME=VALUE with a finite numeric value.')
    name,raw_value=raw.split('=',1)
    name=name.strip()
    if not name:
        raise CallerError('--metric requires a nonempty metric name before =.')
    try:
        parsed=float(raw_value.strip())
    except ValueError as error:
        raise CallerError(f'--metric {name!r} requires a finite numeric value.') from error
    if not math.isfinite(parsed):
        raise CallerError(f'--metric {name!r} requires a finite numeric value.')
    return dict(name=name,value=parsed)


def _build_cli_result_declaration(*, registers, retains, metrics, label, candidate_metric=None):
    registers=list(registers or [])
    retains=list(retains or [])
    raw_metrics=list(metrics or [])
    if label is not None:
        if not isinstance(label,str) or not label.strip():
            raise CallerError('--candidate-label requires a nonempty description.')
        if len(registers)!=1:
            raise CallerError('--candidate-label requires exactly one --register artifact.')
    if candidate_metric is not None:
        if not isinstance(candidate_metric,str) or not candidate_metric.strip():
            raise CallerError('--candidate-metric requires a nonempty observed metric name.')
        if len(registers)!=1:
            raise CallerError('--candidate-metric requires exactly one --register artifact; use result.json for multiple candidate metric bindings.')
        candidate_metric=candidate_metric.strip()
    if not (registers or retains or raw_metrics):
        return None
    parsed_metrics=[]
    seen_metrics=set()
    for raw in raw_metrics:
        item=_parse_cli_metric(raw)
        if item['name'] in seen_metrics:
            raise CallerError(f'Duplicate --metric name {item["name"]!r}.')
        seen_metrics.add(item['name'])
        parsed_metrics.append(item)
    outputs=[]
    seen_outputs=set()
    for option,items in (('--retain',retains),('--register',registers)):
        for raw_path in items:
            try:checked=_check_artifact_declaration_path(raw_path,option=option)
            except ValueError as error:raise CallerError(str(error)) from error
            if checked not in seen_outputs:
                seen_outputs.add(checked)
                outputs.append(dict(path=checked))
    candidates=[]
    seen_candidates=set()
    for raw_path in registers:
        if raw_path in seen_candidates:
            raise CallerError(f'Duplicate --register artifact {raw_path!r}.')
        seen_candidates.add(raw_path)
        entry=dict(artifact=raw_path)
        if label is not None:entry['label']=label.strip()
        if candidate_metric is not None:entry['metric']=candidate_metric
        candidates.append(entry)
    declaration=dict(version=1,metrics=parsed_metrics,outputs=outputs)
    if parsed_metrics:
        declaration['metric_sources']=[dict(name=item['name'],source='cli_declared') for item in parsed_metrics]
    if candidates:declaration['candidates']=candidates
    try:return validate_result_declaration(declaration)
    except ValueError as error:raise CallerError(str(error)) from error


def _build_cli_research_request(config, *, declare=None, revise=None, merge=None, predecessors=None,
        retire=None, resume=None, mechanism=None, question=None, criterion=None, exploration=False, batch=True):
    from . import worker_research
    if not worker_research.enabled(config) or config.get('scope',{}).get('role')!='W':
        raise CallerError('Live experiment declarations require the frozen W-first strategy')
    actions = [(name, val) for name, val in (
        ('declare', declare), ('revise', revise), ('merge', merge), ('retire', retire), ('resume', resume)
    ) if val is not None]
    if len(actions) > 1:
        raise CallerError('Choose at most one of --declare, --revise, --merge, --retire or --resume.')
    predecessors = list(predecessors or [])
    if predecessors and merge is None:
        raise CallerError('--from requires --merge.')
    if exploration and declare is None and revise is None and merge is None:
        raise CallerError('--exploration requires --declare, --revise or --merge.')
    if criterion is not None and question is None:
        raise CallerError('--criterion requires --question.')
    if question is not None and (not isinstance(question,str) or not question.strip()):
        raise CallerError('--question requires a nonempty string.')
    if retire is not None and (question is not None or criterion is not None):
        raise CallerError('--retire cannot update an experiment question.')
    step = (config.get('scope') or {}).get('step')

    def normalize_new_ref(raw):
        if not isinstance(raw, str) or not raw.strip():
            raise CallerError('Mechanism name must be nonempty.')
        ref = raw.strip()
        if '.' not in ref and type(step) is int and step > 0:
            if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', ref) is None:
                raise CallerError('New mechanism name must start with an ASCII letter and contain only ASCII letters, digits, underscore or hyphen.')
            ref = f'w{step:03d}.{ref}'
        return ref

    if actions:
        action, raw_ref = actions[0]
        if action in {'declare', 'merge'}:
            ref = normalize_new_ref(raw_ref)
        else:
            if not isinstance(raw_ref, str) or not raw_ref.strip():
                raise CallerError(f'--{action} requires an exact existing mechanism_ref.')
            ref = raw_ref.strip()
        if action == 'retire' and batch:
            raise CallerError('--retire is only valid on exp research-declare.')
        row = dict(action=action, mechanism_ref=ref)
        if action in {'declare', 'revise', 'merge'}:
            if not isinstance(question, str) or not question.strip():
                raise CallerError(f'--{action} requires a nonempty --question.')
            row['question'] = question.strip()
            if exploration:
                row['exploration'] = True
            if action == 'merge':
                if not predecessors:
                    raise CallerError('--merge requires at least one --from <mechanism_ref>.')
                row['predecessors'] = [item.strip() for item in predecessors]
        elif question is not None and criterion is None:
            raise CallerError('Updating an experiment question with --resume requires both --question and --criterion.')
        payload = dict(declarations=[row])
        if action != 'retire':
            payload['mechanism_ref'] = ref
        if criterion is not None:
            if not isinstance(criterion, str) or not criterion.strip():
                raise CallerError('--criterion requires a nonempty string.')
            payload['experiment_question'] = dict(question=question.strip(), change_criterion=criterion.strip())
        try:
            return worker_research.request(payload, batch=batch)
        except (ValueError, TypeError, KeyError) as error:
            raise CallerError(str(error)) from error

    if question is not None:
        if not batch:
            raise CallerError('research-declare requires --declare, --revise, --merge, --retire, --resume or --research.')
        if not isinstance(mechanism, str) or not mechanism.strip():
            raise CallerError('--question without --declare/--revise/--merge requires --mechanism <mechanism_ref>.')
        if not isinstance(criterion, str) or not criterion.strip():
            raise CallerError('Updating an experiment question on an existing --mechanism requires both --question and --criterion.')
        payload = dict(mechanism_ref=mechanism.strip(),
            experiment_question=dict(question=question.strip(), change_criterion=criterion.strip()))
        try:
            return worker_research.request(payload, batch=True)
        except (ValueError, TypeError, KeyError) as error:
            raise CallerError(str(error)) from error
    return None


def resolve_call_id(records, raw_id):
    """Resolve an exact call_id or a short ordinal handle like C001/P001."""
    stripped = raw_id.strip() if isinstance(raw_id, str) else ''
    if re.fullmatch(r'[CP]\d{1,6}', stripped):
        sci_calls, probe_calls = partition_calls(records)
        return resolve_call_reference(
            raw_id,
            [path.name for path in sci_calls],
            probe_call_ids=[path.name for path in probe_calls],
        )
    return resolve_call_reference(raw_id, (), probe_call_ids=())


def resolve_call_reference(raw_id, call_ids, *, probe_call_ids=None):
    """Resolve against the operation owner's already observed call inventory."""
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise CallerError('--call-id requires an exact call ID or short handle such as C001 or P001.')
    value = raw_id.strip()
    if probe_call_ids is None:
        sci_ids = [cid for cid in call_ids if not cid.startswith('probe-')]
        probe_ids = [cid for cid in call_ids if cid.startswith('probe-')]
    else:
        sci_ids = list(call_ids)
        probe_ids = list(probe_call_ids)
    match_c = re.fullmatch(r'C(\d{1,6})', value)
    if match_c is not None and value not in sci_ids and value not in probe_ids:
        ordinal = int(match_c.group(1))
        calls = sorted(sci_ids)
        if 1 <= ordinal <= len(calls):
            return calls[ordinal - 1]
        raise CallerError(f'Short call handle {value!r} does not match any recorded call (1..{len(calls)}).')
    match_p = re.fullmatch(r'P(\d{1,6})', value)
    if match_p is not None and value not in sci_ids and value not in probe_ids:
        ordinal = int(match_p.group(1))
        probes = sorted(probe_ids)
        if 1 <= ordinal <= len(probes):
            return probes[ordinal - 1]
        raise CallerError(f'Short probe handle {value!r} does not match any recorded probe call (1..{len(probes)}).')
    if ID.fullmatch(value) and value not in {'.','..'}:
        return value
    raise CallerError(f'Invalid --call-id {value!r}; pass an exact call ID or short handle such as C001 or P001.')


def call_registrations(call_dir, *, call_id, scope):
    """Load and validate append-only immutable post-hoc candidate registrations for one call."""
    root = Path(call_dir) / 'registrations'
    if root.is_symlink():
        raise IntegrityError('Call registration directory must be a regular directory')
    if not root.exists():
        return []
    if not root.is_dir():
        raise IntegrityError('Call registration directory must be a regular directory')
    entries = []
    seen_artifacts = set()
    for index, path in enumerate(sorted(root.iterdir()), 1):
        if path.is_symlink() or not path.is_file() or path.name!=f'{index:04d}.json':
            raise IntegrityError('Unexpected entry in immutable call registrations directory')
        doc = json.loads(read(path, MAX_BYTES))
        if (not isinstance(doc, dict) or set(doc)!={'version','call_id','scope','sequence','declaration'}
                or type(doc.get('version')) is not int or doc['version'] != 1
                or doc.get('call_id') != call_id or doc.get('scope') != scope
                or type(doc.get('sequence')) is not int or doc['sequence'] != index
                or not isinstance(doc.get('declaration'), dict)):
            raise IntegrityError('Call candidate registration changed its original binding')
        decl = doc['declaration']
        if (set(decl) - {'artifact', 'label', 'metric'} or 'artifact' not in decl):
            raise IntegrityError('Call candidate registration declaration shape changed')
        if any(key in decl and (not isinstance(decl[key],str) or not decl[key].strip())
                for key in ('label','metric')):
            raise IntegrityError('Call candidate registration label or metric changed')
        try:
            _check_artifact_declaration_path(decl['artifact'], option='--artifact')
        except ValueError as error:
            raise IntegrityError('Call candidate registration artifact path invalid') from error
        if decl['artifact'] in seen_artifacts:
            raise IntegrityError('Duplicate post-hoc candidate registration artifact')
        seen_artifacts.add(decl['artifact'])
        entries.append(dict(sequence=index, declaration=decl, path=path))
    return entries


@_configuration_effect
def _repair_research_head(config):
    from . import worker_research
    with Records(config).admission_lease():
        worker_research.load(config, recover=True)


def _compiled_publication_proof(path):
    observed=proof(path)
    digest=_file_sha256(path)
    if proof(path)!=observed:
        raise IntegrityError('Compiled implementation original changed during observation')
    return dict(observed,sha256=digest)


def _recover_compiled_publication(config,row,*,read_only=False):
    """Own the managed compiler's frozen package and same-inode stub publication."""
    from . import atomic_files, contracts as c, experiment_client, instance_archive
    reference=row.get('result_ref');completed=row.get('state')=='completed'
    if reference is None:
        if completed:raise IntegrityError('Committed compilation lost its publication binding')
        return None
    if (config.get('worker_view_version')!=1 or config.get('scope',{}).get('role')!='W'
            or not isinstance(reference,dict) or reference.get('kind')!='compile'
            or reference.get('scope')!=config.get('scope')
            or reference.get('record_dir')!=config.get('record_dir')
            or reference.get('configuration_sha256')!=hashlib.sha256(encoded(config)).hexdigest()
            or not isinstance(reference.get('response'),dict)
            or not isinstance(reference.get('source'),str)
            or not Path(reference['source']).is_absolute() or '\0' in reference['source']
            or '..' in Path(reference['source']).parts or row.get('source_path')!=reference['source']
            or not isinstance(reference.get('aliases'),dict)
            or any(not isinstance(key,str) or not isinstance(value,str)
                for key,value in reference['aliases'].items())):
        raise IntegrityError('Compiled publication lost its frozen invocation binding')
    root=experiment_client.root_for_configuration(config)
    work=c.workspace(root,config['scope']['step'])
    try:
        public=reference['public'];package=reference['package'];client=reference['client']
        destination=Path(public['path']);package_path=Path(package['path']);client_path=Path(client['path'])
        marker=Path(reference['path']);identity=row['staged_file_identity'];digest=row['expected_sha256']
        if (not destination.is_absolute() or '..' in destination.parts
                or not destination.is_relative_to(work/'artifacts') or destination.resolve()!=destination
                or any(part.casefold()==c.COMPILE_STAGING_DIRECTORY for part in destination.relative_to(work/'artifacts').parts)
                or row.get('destination_path')!=str(destination)
                or package_path.parent.parent!=Path(config['record_dir']).parent/'implementations'
                or re.fullmatch(r'I[0-9]{3,}',package_path.parent.name) is None
                or package_path.name!='package.json' or client_path!=package_path.parent/'client.json'
                or marker!=package_path.parent/'publication.json'
                or reference['response'].get('status')!='compiled'
                or reference['response'].get('path')!=str(destination.relative_to(work))
                or type(identity) is not list or len(identity)!=4
                or any(type(part) is not int for part in identity)
                or list(public['file_stat'])!=identity or public['size_bytes']!=identity[2]
                or not isinstance(digest,str) or re.fullmatch(r'[0-9a-f]{64}',digest) is None
                or public['sha256']!=digest):
            raise IntegrityError('Compiled publication escaped its original namespace')
    except (KeyError,TypeError,ValueError,AttributeError) as error:
        raise IntegrityError('Compiled publication binding is malformed') from error

    def verify(path,expected):
        try:
            st=path.lstat()
            if not stat.S_ISREG(st.st_mode) or path.resolve()!=path:
                raise IntegrityError('Compiled publication original is not an ordinary file')
            observed=_compiled_publication_proof(path)
            if (observed['path']!=str(path) or list(observed['file_stat'])!=list(expected['file_stat'])
                    or observed['size_bytes']!=expected['size_bytes'] or observed['sha256']!=expected['sha256']):
                raise IntegrityError('Compiled publication original changed')
            return observed
        except (OSError,KeyError,TypeError,ValueError) as error:
            raise IntegrityError('Compiled publication original is unavailable or changed') from error

    verify(package_path,package);verify(client_path,client)
    expected_client=dict(worker_implementation_version=1,implementation_ref=package_path.parent.name)
    package_original={key:value for key,value in package.items() if key!='sha256'}
    if json.loads(read(client_path))!=json.loads(encoded(dict(
            client=expected_client,public_path=str(destination),package=package_original))):
        raise IntegrityError('Compiled client differs from its frozen package')
    staged=None
    if row.get('staged_path') is not None:
        try:staged=Path(row['staged_path'])
        except TypeError as error:raise IntegrityError('Compiled staging path is malformed') from error
        reserved = (staged.parent == destination.parent / c.COMPILE_STAGING_DIRECTORY
            and staged.name.startswith('.stub-'))
        # Completed receipts can still name the already retired same-directory alias.
        retired = (completed and staged.parent == destination.parent
            and staged.name.startswith('.scid-compile-'))
        if (not staged.is_absolute() or '..' in staged.parts or staged.parent.resolve()!=staged.parent
                or not (reserved or retired)):
            raise IntegrityError('Compiled staging path escaped its output directory')
    try:destination.lstat();public_exists=True
    except FileNotFoundError:public_exists=False
    staged_exists=False
    if staged is not None:
        try:staged.lstat();staged_exists=True
        except FileNotFoundError:pass
        if staged_exists:
            verify(staged,{**public,'path':str(staged)})
            if staged.stat().st_mode & 0o222:
                raise IntegrityError('Compiled staging original is no longer read-only')
    if not public_exists:
        if completed:raise IntegrityError('Committed compiled stub is unavailable')
        if read_only or not staged_exists:return None
        instance_archive._publish(staged,destination)
        staged_exists=False
    verify(destination,public)
    if (destination.stat().st_mode & 0o222 or staged_exists
            or json.loads(read(destination))!=expected_client):
        raise IntegrityError('Compiled public stub differs from its frozen client')
    marker_doc=dict(package=package,client=client,public=public)
    try:
        marker_stat=marker.lstat()
    except FileNotFoundError:
        if completed:raise IntegrityError('Committed compiled publication marker is unavailable')
        if read_only:return None
        # A prior rename may have installed the stub before directory syncs.
        atomic_files._sync_directory(destination.parent)
        if staged is not None:atomic_files._sync_directory(staged.parent)
        atomic_files.publish_bytes(marker,encoded(marker_doc),mode=0o400)
    else:
        if (not stat.S_ISREG(marker_stat.st_mode) or marker.resolve()!=marker
                or marker_stat.st_mode & 0o222
                or _file_sha256(marker)!=hashlib.sha256(encoded(marker_doc)).hexdigest()):
            raise IntegrityError('Compiled publication marker changed')
    return dict(reference['response'])


def recover_staged_publication(config, row, *, read_only=False):
    """Verify or recover one staged metadata publication from its SQLite ledger row."""
    from . import contracts as c, worker_research
    if config.get('scope') is not None:
        from .protocol import require_scope
        require_scope(config['scope'])
    if not isinstance(row, dict):
        raise IntegrityError('Staged publication recovery requires a submission ledger row')
    command = row.get('command')
    if command=='compile':
        if read_only:
            return _recover_compiled_publication(config,row,read_only=True)
        with instance_owner.lease_for_configuration(config), c.record_writer(Path(config['record_dir'])):
            return _recover_compiled_publication(config,row)
    if command not in {'register', 'memo', 'research-declare'}:
        raise IntegrityError('Unsupported staged publication command')
    completed_state = row.get('state') == 'completed'
    result_ref = row.get('result_ref')
    if result_ref is None:
        if completed_state:
            raise IntegrityError('Committed publication record lost its result reference')
        return None
    if (not isinstance(result_ref, dict) or result_ref.get('kind') != command
            or not isinstance(result_ref.get('response'), dict)):
        raise IntegrityError('Staged publication result reference is malformed')
    if command == 'research-declare' and result_ref.get('noop') is True and result_ref.get('path') is None:
        if (row.get('destination_path') is not None
                or row.get('staged_file_identity') is not None
                or row.get('expected_sha256') is not None):
            raise IntegrityError('No-op research declaration has unexpected file bindings')
        init_state = worker_research.initial(config)
        if (result_ref.get('revision') != init_state['revision']
                or result_ref['response'].get('status') != 'research_declared'
                or result_ref['response'].get('research') != worker_research.project(init_state)):
            raise IntegrityError('No-op research declaration differs from its initial task state')
        try:
            worker_research.load(config, recover=False)
        except (OSError, ValueError) as error:
            raise IntegrityError('Research declaration head is unreadable') from error
        return dict(result_ref['response'])

    dest_str = row.get('destination_path')
    identity = row.get('staged_file_identity')
    expected_sha256 = row.get('expected_sha256')
    if (not isinstance(dest_str, str) or not dest_str or result_ref.get('path') != dest_str
            or type(identity) is not list or len(identity) != 4
            or any(type(part) is not int for part in identity)
            or not isinstance(expected_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_sha256) is None):
        raise IntegrityError('Staged publication identity is malformed')

    record_root = Path(config['record_dir'])
    dest = Path(dest_str)
    if not dest.is_absolute() or '..' in dest.parts:
        raise IntegrityError('Staged publication escaped its original record namespace')

    call_id = None
    original_limit = MAX_BYTES
    if command == 'memo':
        if dest.parent != record_root / 'memos' or re.fullmatch(r'M[0-9]{3,}\.json', dest.name) is None:
            raise IntegrityError('Staged memo escaped its original record namespace')
    elif command == 'research-declare':
        if dest.parent != record_root / 'research' or re.fullmatch(r'[0-9]{6}\.json', dest.name) is None:
            raise IntegrityError('Staged research declaration escaped its original record namespace')
    else:  # register
        call_id = result_ref.get('call_id')
        if (not isinstance(call_id, str) or not ID.fullmatch(call_id) or call_id in {'.', '..'}
                or row.get('call_id') != call_id):
            raise IntegrityError('Staged registration lost its exact original call binding')
        call_dir = record_root / 'calls' / call_id
        if not (dest == call_dir / 'completed.json'
                or (dest.parent == call_dir / 'registrations'
                    and re.fullmatch(r'[0-9]{4}\.json', dest.name) is not None)):
            raise IntegrityError('Staged registration escaped its original record namespace')
        if dest == call_dir / 'completed.json':
            original_limit = None

    try:
        st = dest.lstat()
    except FileNotFoundError:
        if completed_state:
            raise IntegrityError('Committed publication original is unavailable') from None
        return None
    except OSError as error:
        raise IntegrityError('Staged publication original is unreadable') from error
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or dest.resolve() != dest:
        raise IntegrityError('Staged publication original must be an ordinary regular file')

    try:
        observed = proof(c.regular(dest, limit=original_limit))
    except (OSError, ValueError) as error:
        raise IntegrityError('Staged publication original is unavailable') from error
    if observed['file_stat'][1] != identity[1]:
        if completed_state:
            raise IntegrityError('Committed publication original changed')
        return None
    if observed['file_stat'][1:] != identity[1:]:
        raise IntegrityError('Staged publication original changed')
    try:
        actual_sha256 = _file_sha256(dest)
        after = proof(c.regular(dest, limit=original_limit))
    except (OSError, ValueError) as error:
        raise IntegrityError('Staged publication original is unreadable') from error
    if actual_sha256 != expected_sha256 or after != observed:
        raise IntegrityError('Staged publication original changed')

    try:
        doc = json.loads(read(dest, original_limit))
    except (OSError, ValueError) as error:
        raise IntegrityError('Staged publication original is malformed') from error

    if command == 'register':
        Records(config).accepted(call_id)
        if not isinstance(doc, dict) or doc.get('call_id') != call_id or doc.get('scope') != config['scope']:
            raise IntegrityError('Staged registration original differs from its call binding')
    elif command == 'memo':
        if (not isinstance(doc, dict) or doc.get('scope') != config['scope']
                or doc.get('memo_id') != result_ref.get('memo_id')):
            raise IntegrityError('Staged memo original differs from its task binding')
    else:  # research-declare
        try:
            state_doc = worker_research.validate_state(doc, config['scope'])
        except ValueError as error:
            raise IntegrityError('Staged research declaration is malformed') from error
        if (state_doc['revision'] != result_ref.get('revision')
                or state_doc['goal_id'] != config.get('worker_research_goal_id')):
            raise IntegrityError('Staged research declaration differs from its task binding')
        if not read_only and not result_ref.get('noop'):
            try:
                head = worker_research.load(config, recover=False)
            except (OSError, ValueError) as error:
                raise IntegrityError('Research declaration head is unreadable') from error
            if head['revision'] < state_doc['revision']:
                _repair_research_head(config)

    if not read_only and isinstance(row.get('staged_path'), str) and row['staged_path']:
        staged = Path(row['staged_path'])
        if (staged.is_absolute() and '..' not in staged.parts
                and staged.parent.name == '.submission-staging'
                and staged.name.startswith('.meta-')):
            try:
                staged_st = staged.lstat()
                if stat.S_ISREG(staged_st.st_mode):
                    staged.unlink(missing_ok=True)
            except OSError:
                pass
    return dict(result_ref['response'])


@_configuration_effect
def publish_registration(config, *, call_id, artifact, label=None, metric=None):
    """Append one immutable post-hoc candidate registration for an already completed call."""
    from . import atomic_files, generic_results
    if config.get('scope',{}).get('role')!='W':
        raise CallerError('Candidate registration requires the exact W task scope.')
    _require_new_execution(config,existing_outputs=True)
    try:
        checked_artifact = _check_artifact_declaration_path(artifact, option='--artifact')
    except ValueError as error:
        raise CallerError(str(error)) from error
    if label is not None and (not isinstance(label, str) or not label.strip()):
        raise CallerError('--label requires a nonempty description.')
    if metric is not None and (not isinstance(metric, str) or not metric.strip()):
        raise CallerError('--metric requires a nonempty metric name from the completed call.')
    records = Records(config)
    with records.lease():
        sci_paths, probe_paths = partition_calls(records)
        sci_call_ids = [path.name for path in sci_paths]
        probe_call_ids = [path.name for path in probe_paths]
        all_call_ids = set(sci_call_ids) | set(probe_call_ids)
        resolved_id = resolve_call_reference(call_id, sci_call_ids, probe_call_ids=probe_call_ids)
        if resolved_id not in all_call_ids:
            raise CallerError(
                'register requires an original call record addressable by the current W task. '
                'Pass C001 or an exact call_id recorded in this task.',
                error='call_outside_current_task')
        if resolved_id.startswith('probe-'):
            raise CallerError('Debug probes retain logs only; run a scientific experiment to register a candidate.')
        try:
            accepted = records.accepted(resolved_id)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise IntegrityError('Accepted execution binding is malformed') from error
        directory = records.directory(resolved_id)
        if generic_results.protocol(accepted['interface']) != LOCAL_RESULT_PROTOCOL:
            raise CallerError('Post-hoc candidate registration requires a local-result-v1 call.')
        completed_path = directory / 'completed.json'
        if not completed_path.exists():
            raise CallerError('Cannot register a candidate before the original call has completed.')
        completed = json.loads(read(completed_path))
        if (not isinstance(completed,dict) or completed.get('call_id') != resolved_id or completed.get('scope') != config['scope']
                or completed.get('mechanism_binding') != accepted.get('mechanism_binding')):
            raise IntegrityError('Completed call binding changed')
        status=completed.get('status')
        if accepted['interface'].get('terminal_evidence')=='local_process':
            terminal=json.loads(read(directory/'terminal.json'))
            status=local_terminal_status(accepted,completed,terminal)
        if status != 'known_success':
            raise CallerError('Only a completed successful call can register a delivery candidate.')
        rel_name = checked_artifact.removeprefix('artifacts/')
        outputs = completed.get('outputs') or []
        matching_outputs = [item for item in outputs if isinstance(item, dict) and item.get('name') == rel_name]
        if len(matching_outputs) != 1:
            raise CallerError(f'Artifact {checked_artifact!r} is not a retained output of call {resolved_id}.')
        retained=matching_outputs[0]
        current=proof(retained['path'])
        if not _matches_retained_file(current,retained):
            raise IntegrityError('Registered candidate retained output changed')
        result_block = completed.get('result') if isinstance(completed.get('result'), dict) else {}
        observed_metrics=generic_results.observed_metrics(result_block)
        request=dict(artifact=checked_artifact)
        if label is not None:request['label']=label.strip()
        if metric is not None:request['metric']=metric.strip()
        def adjudicate(existing):
            declaration,conflict=generic_results.adjudicate_candidate(existing,request,
                observed_metrics=observed_metrics,merge=False)
            if conflict is not None:
                raise CallerError('The requested candidate fields conflict with the original declaration or its observed metrics.',
                    error=conflict['code'])
            return declaration
        base_candidates = result_block.get('candidates', []) if isinstance(result_block.get('candidates'), list) else []
        existing_regs = call_registrations(directory, call_id=resolved_id, scope=config['scope'])
        step = config['scope']['step']
        projected=generic_results.candidates([dict(call_id=resolved_id,scope=config['scope'],status=status,
            result_protocol=LOCAL_RESULT_PROTOCOL,execution=dict(result=result_block),outputs=outputs,
            completed={},candidate_registrations=existing_regs)])
        ordinal = sci_call_ids.index(resolved_id) + 1
        reference = f'W{step:03d}-C{ordinal:03d}/{checked_artifact}'
        def registration_response(item,index,*,already_registered):
            candidate_id=f'local-{step:03d}-{resolved_id}-{index:03d}'
            response=dict(status='registered',call_id=resolved_id,candidate_id=candidate_id,
                reference=reference,artifact=checked_artifact,already_registered=already_registered)
            if item.get('label') is not None:response['label']=item['label']
            return _candidate_view(config,response,candidate_references={candidate_id:reference})
        def existing_response(item,index,receipt):
            candidate_id=f'local-{step:03d}-{resolved_id}-{index:03d}'
            if sum(item['id']==candidate_id for item in projected)!=1:
                raise IntegrityError('Existing candidate registration has no exact retained output mapping')
            adjudicate(item)
            response=registration_response(item,index,already_registered=True)
            ctx=_SUBMISSION_LEDGER_CONTEXT.get()
            if ctx is not None:
                existing_proof=proof(receipt)
                existing_digest=_file_sha256(receipt)
                result_ref=dict(kind='register',path=str(receipt),call_id=resolved_id,response=response)
                ctx.record_staged_publication(
                    call_id=resolved_id,
                    destination_path=str(receipt),
                    staged_path=None,
                    staged_file_identity=list(existing_proof['file_stat']),
                    expected_sha256=existing_digest,
                    result_ref=result_ref,
                )
                ctx.record_receipt('register',result_ref)
            return response
        for idx, item in enumerate(base_candidates, 1):
            if isinstance(item, dict) and item.get('artifact') == checked_artifact:
                return existing_response(item,idx,completed_path)
        for reg in existing_regs:
            if reg['declaration'].get('artifact') == checked_artifact:
                idx = len(base_candidates) + reg['sequence']
                return existing_response(reg['declaration'],idx,reg['path'])
        declaration = adjudicate(None)
        sequence = len(existing_regs) + 1
        if sequence>9999:
            raise CallerError('This call has reached its immutable registration sequence limit.')
        reg_dir = directory / 'registrations'
        reg_dir.mkdir(parents=True, exist_ok=True)
        reg_path = reg_dir / f'{sequence:04d}.json'
        record = dict(version=1, sequence=sequence, call_id=resolved_id, scope=config['scope'], declaration=declaration)
        response=registration_response(declaration,len(base_candidates)+sequence,already_registered=False)
        result_ref=dict(kind='register',path=str(reg_path),call_id=resolved_id,response=response)
        _publish_staged_metadata(reg_path,encoded(record),kind='register',result_ref=result_ref,call_id=resolved_id)
        return response


_MEMO_KINDS = frozenset({'finding', 'negative', 'open', 'next'})


_MEMO_REF_PREFIXES = (
    'artifacts/',
    'experiments/',
    'inputs/',
    'work/retained-experiments/',
    'work/execution-results/research-notes/',
)


def _call_outputs_info(call_dir):
    """Collect retained scientific outputs (name and optional size) for one completed call."""
    observation_path = call_dir / 'execution-observation.json'
    completed_path = call_dir / 'completed.json'
    if not observation_path.exists() and not completed_path.exists():
        return None
    names = []
    sizes = {}
    seen = set()
    def add_rows(rows):
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            name = item.get('name')
            if isinstance(name, str) and name not in seen:
                seen.add(name)
                names.append(name)
                size = item.get('size_bytes')
                if type(size) is int and size >= 0:
                    sizes[name] = size
                elif isinstance(item.get('path'), str):
                    try:
                        sizes[name] = Path(item['path']).stat().st_size
                    except OSError:
                        pass
    if observation_path.exists():
        observed = json.loads(read(observation_path))
        if isinstance(observed.get('scientific_outputs'), list):
            add_rows(observed['scientific_outputs'])
            return names, sizes
    if completed_path.exists():
        completed = json.loads(read(completed_path))
        add_rows(completed.get('outputs'))
    return names, sizes


def _observe_memo_directory(work, value):
    """Check a public path without following links or requiring a future file."""
    if work is None:
        return False
    path = work
    for part in value.split('/'):
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return False
        except OSError as error:
            raise CallerError(f'Cannot inspect --ref {value!r} ({error.strerror}). '
                'Choose an accessible public file path.') from None
        if not stat.S_ISDIR(mode):
            return False
    return True


def _resolve_memo_ref(records, raw_ref, *, scope, work):
    value = raw_ref.strip() if isinstance(raw_ref, str) else ''
    if not value:
        raise CallerError('--ref requires a nonempty evidence reference or short call handle such as C001.')
    scoped_value = value
    qualified = False
    if isinstance(scope, dict) and isinstance(scope.get('role'), str) and type(scope.get('step')) is int:
        prefix = f'{scope["role"]}{scope["step"]:03d}-'
        if value.startswith(prefix) and re.fullmatch(r'C\d{1,6}(?:/(.+))?', value[len(prefix):]) is not None:
            scoped_value = value[len(prefix):]
            qualified = True
    match = re.fullmatch(r'(C\d{1,6})(?:/(.+))?', scoped_value)
    if match is not None:
        handle, requested = match.groups()
        if requested is not None and any(part in ('', '.', '..') for part in requested.split('/')):
            raise CallerError('--ref requires an exact retained output path after the call handle.')
        call_id = resolve_call_id(records, handle)
        info = _call_outputs_info(records.directory(call_id))
        if info is None:
            raise CallerError(f'{value} has no completed evidence yet.')
        names, sizes = info
        if requested is not None:
            # Returned step-qualified references have exactly one artifacts/
            # envelope. Only unqualified shorthand accepts both legacy aliases.
            aliases = ({requested.removeprefix('artifacts/')} if qualified
                else {requested, requested.removeprefix('artifacts/')})
            choices = [name for name in names if name in aliases]
            if len(choices) > 1:
                root = (f'{scope["role"]}{scope["step"]:03d}-{handle}/artifacts/' if scope
                    else f'work/retained-experiments/{call_id}/outputs/')
                raise CallerError(f'{value} matches multiple retained outputs. Use ' + ' or '.join(root + name for name in choices))
            if not choices:
                if requested.removeprefix('artifacts/') in {'execution-logs/stdout.txt','execution-logs/stderr.txt'}:
                    raise CallerError(f'{value} is absent from the retained output list. Check exp collect --call-id {handle} for published logs.')
                raise CallerError(f'{value} does not identify a retained output. Use the exact output path from exp collect --call-id {handle}.')
            return f'work/retained-experiments/{call_id}/outputs/{choices[0]}'
        data = [name for name in names if name != 'result.json' and not name.startswith('execution-logs/')]
        if data:
            choices = data
        elif 'result.json' in names:
            choices = ['result.json']
        elif 'execution-logs/stdout.txt' in names or 'execution-logs/stderr.txt' in names:
            has_stdout = 'execution-logs/stdout.txt' in names
            has_stderr = 'execution-logs/stderr.txt' in names
            stdout_size = sizes.get('execution-logs/stdout.txt')
            stderr_size = sizes.get('execution-logs/stderr.txt')
            if has_stderr and (not has_stdout or (stdout_size == 0 and (stderr_size is None or stderr_size > 0))):
                choices = ['execution-logs/stderr.txt']
            else:
                choices = ['execution-logs/stdout.txt']
        else:
            choices = names
        if not choices:
            raise CallerError(f'{value} has no retained outputs. Check exp collect --call-id {handle} for published logs.')
        if len(choices) != 1:
            raise CallerError(
                f'{value} does not identify one retained output. '
                f'Use {handle}/artifacts/<name> or its exact output path as --ref.')
        return f'work/retained-experiments/{call_id}/outputs/{choices[0]}'
    if value.startswith('/') or any(part in ('', '.', '..') for part in value.removesuffix('/').split('/')):
        raise CallerError('--ref requires a public evidence path or an assigned handle.')
    if re.fullmatch(r'[HWAE]\d{3,}-C\d{3,}(?:/.*)?', value) is not None or value.startswith('local-'):
        raise CallerError(
            '--ref requires an evidence path (such as C001, C001/artifacts/<name>, artifacts/<name>, '
            'W001-I001 or inputs/...), not another step\'s candidate reference.')
    if re.fullmatch(r'[HWAE]\d{3,}-I\d{3,}', value):
        return value
    if not value.startswith(_MEMO_REF_PREFIXES):
        raise CallerError(
            '--ref must be a public evidence path (artifacts/..., inputs/..., work/retained-experiments/..., '
            'W001-I001, or current-step C001 / C001/artifacts/<name>).')
    # Probe logs are visible for debugging but never sealed as managed outputs.
    if value.startswith('work/retained-experiments/probe-'):
        raise CallerError(f'--ref {value!r} points to a diagnostic probe. Probe logs cannot be sealed as evidence. '
            'Cite an exact scientific output such as C001/artifacts/<name> or an input file.')
    if (value.endswith('/') or re.fullmatch(r'work/retained-experiments/[^/]+(?:/outputs)?', value)
            or _observe_memo_directory(work, value)):
        raise CallerError(f'--ref {value!r} is a directory. Cite one exact file, such as C001/artifacts/<name>.')
    return value


def load_memos(record_dir, *, scope):
    root = Path(record_dir) / 'memos'
    if root.is_symlink():
        raise IntegrityError('Memo directory must be a regular directory')
    if not root.exists():
        return []
    if not root.is_dir():
        raise IntegrityError('Memo directory must be a regular directory')
    rows = []
    entries = list(root.iterdir())
    if any(re.fullmatch(r'M[0-9]{3,}\.json', path.name) is None for path in entries):
        raise IntegrityError('Unexpected entry in immutable memos directory')
    for index, path in enumerate(sorted(entries, key=lambda path: (len(path.name), path.name)), 1):
        if path.name != f'M{index:03d}.json' or path.is_symlink() or not path.is_file():
            raise IntegrityError('Unexpected entry in immutable memos directory')
        doc = json.loads(read(path, MAX_BYTES))
        if (not isinstance(doc, dict) or doc.get('version') != 1
                or doc.get('scope') != scope or doc.get('sequence') != index
                or doc.get('memo_id') != f'M{index:03d}'):
            raise IntegrityError('Memo original changed its binding')
        rows.append(doc)
    return rows


@_configuration_effect
def publish_memo(config, *, kind, text, refs=(), applicability=None, action=None, question=None, supersedes=None):
    """Record one immutable W research memo via a single CLI line."""
    from . import atomic_files, worker_research
    if not worker_research.enabled(config) or (config.get('scope') or {}).get('role') != 'W':
        raise CallerError('Research memos require an assigned research W.')
    work = _require_new_execution(config,existing_outputs=True)
    if action is not None and (kind != 'next' or not action.strip()):
        raise CallerError('--action requires --kind next and a nonempty action.')
    if applicability is not None and (kind == 'next' or not applicability.strip()):
        raise CallerError('--applicability requires an evidence memo and a nonempty scope.')
    if kind not in _MEMO_KINDS:
        raise CallerError(f'--kind must be one of: {", ".join(sorted(_MEMO_KINDS))}.')
    if not isinstance(text, str) or not text.strip():
        raise CallerError('--text requires a nonempty statement.')
    if kind == 'negative' and (not isinstance(applicability, str) or not applicability.strip()):
        raise CallerError('--kind negative requires --applicability describing the tested scope.')
    if kind == 'next' and refs:
        raise CallerError('--ref belongs to a finding, negative or open question.')
    records = Records(config)
    resolved_refs = [_resolve_memo_ref(records, item, scope=config['scope'], work=work) for item in (refs or [])]
    if kind in {'finding', 'negative', 'open'} and not resolved_refs:
        raise CallerError(f'--kind {kind} requires at least one --ref (such as C001 or an artifact/input path).')
    with records.lease():
        existing = load_memos(config['record_dir'], scope=config['scope'])
        if supersedes is not None:
            if not any(row['memo_id'] == supersedes for row in existing):
                raise CallerError(f'--supersedes {supersedes!r} does not match an existing memo in this task.')
        sequence = len(existing) + 1
        memo_id = f'M{sequence:03d}'
        memo_dir = Path(config['record_dir']) / 'memos'
        memo_dir.mkdir(parents=True, exist_ok=True)
        doc = dict(version=1, sequence=sequence, memo_id=memo_id, scope=config['scope'],
            kind=kind, text=text.strip(), refs=resolved_refs)
        if applicability is not None:
            doc['applicability'] = applicability.strip()
        if action is not None:
            doc['action'] = action.strip()
        if question is not None and question.strip():
            doc['question'] = question.strip()
        if supersedes is not None:
            doc['supersedes'] = supersedes
        body = encoded(doc)
        if len(body) > MAX_BYTES:
            raise CallerError('Memo exceeds the accepted record size.')
        result=dict(status='memo_recorded', memo_id=memo_id, kind=kind, refs=resolved_refs)
        if resolved_refs:
            result['evidence_binding'] = 'pending_seal'
        path=memo_dir / f'{memo_id}.json'
        result_ref=dict(kind='memo', path=str(path), memo_id=memo_id, response=result)
        _publish_staged_metadata(path, body, kind='memo', result_ref=result_ref)
        return result


def compile_memo_memory(record_dir, *, scope):
    """Compile recorded CLI memos for one W step into a standard research_memory snapshot."""
    memos = load_memos(record_dir, scope=scope)
    if not memos:
        return None
    superseded = {row['supersedes'] for row in memos if row.get('supersedes')}
    question = ''
    clues = []
    next_step = None
    for row in memos:
        if row['memo_id'] in superseded:
            continue
        if row.get('question'):
            question = row['question']
        if row['kind'] == 'next':
            next_step = dict(action=row.get('action') or 'continue', reason=row['text'])
            continue
        relation = 'opposes' if row['kind'] == 'negative' else ('supports' if row['kind'] == 'finding' else 'unknown')
        evidence = [dict(ref=ref, relation=relation, note=row['text'][:160]) for ref in row.get('refs', [])]
        clue = dict(evidence=evidence)
        if row.get('applicability'):
            clue['applicability'] = row['applicability']
        if row['kind'] == 'finding':
            clue['observed_fact'] = row['text']
        elif row['kind'] == 'negative':
            clue['limited_negative'] = row['text']
        elif row['kind'] == 'open':
            clue['open_question'] = row['text']
        clues.append(clue)
    result = dict(question=question, clues=clues)
    if next_step is not None:
        result['next_step'] = next_step
    return result


def _observe_fetch_destination(work, destination, *, allow_existing=False):
    """Acquire the ordinary import path at this operation's writer boundary."""
    message = '--to must name a new ordinary file inside the assigned workspace code/ or work/imports/.'
    work = Path(work).absolute()
    destination = Path(destination)
    if not destination.is_absolute():
        destination = work / destination
    if (work.resolve() != work or not work.is_dir() or destination.resolve() != destination
            or destination.is_symlink() or destination.exists()
            and (not allow_existing or not destination.is_file())):
        raise CallerError(message)
    roots = (work / 'code', work / 'work' / 'imports')
    if not any(destination != root and destination.is_relative_to(root) for root in roots):
        raise CallerError(message)
    for parent in destination.parents:
        if parent == work:
            break
        if parent.exists() and not parent.is_dir():
            raise CallerError(message)
    return destination


def _fetch_receipts(records):
    directory = records.root / 'fetches'
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise IntegrityError('Fetch receipt directory must be an ordinary directory')
    receipts = []
    for index, path in enumerate(sorted(directory.iterdir()) if directory.exists() else [], 1):
        if path.is_symlink() or not path.is_file() or path.name != f'{index:04d}.json':
            raise IntegrityError('Unexpected entry in immutable fetch receipt directory')
        try:
            value = json.loads(read(path, MAX_BYTES))
        except (OSError, ValueError) as error:
            raise IntegrityError('Fetch receipt is unreadable') from error
        if (not isinstance(value, dict)
                or set(value) != {'version', 'sequence', 'scope', 'submission', 'source',
                                  'path', 'relative_path', 'size_bytes', 'sha256', 'file_stat'}
                or value['version'] != 3
                or type(value['sequence']) is not int or value['sequence'] != index
                or value['scope'] != records.config['scope']
                or not isinstance(value['source'], str) or not value['source']
                or not isinstance(value['path'], str) or not value['path']
                or not isinstance(value['relative_path'], str) or not value['relative_path']
                or type(value['size_bytes']) is not int or value['size_bytes'] < 0
                or not isinstance(value['sha256'], str) or re.fullmatch(r'[0-9a-f]{64}', value['sha256']) is None
                or type(value['file_stat']) is not list or len(value['file_stat']) != 4
                or any(type(item) is not int for item in value['file_stat'])
                or value['file_stat'][2] != value['size_bytes']):
            raise IntegrityError('Fetch receipt changed its original task binding')
        submission = value['submission']
        if submission is not None and (
                not isinstance(submission, dict)
                or set(submission) != {'step', 'submission_ref'}
                or type(submission['step']) is not int or submission['step'] < 1
                or submission['step'] != records.config['scope']['step']
                or not isinstance(submission['submission_ref'], str) or not submission['submission_ref']):
            raise IntegrityError('Fetch receipt changed its original task binding')
        receipts.append((path, value))
    return receipts


def _fetch_file_matches(path, expected_identity, expected_sha256, *, context=None):
    """Observe both generation and bytes; equal content never adopts a replacement."""
    if (type(expected_identity) is not list or len(expected_identity) != 4
            or any(type(item) is not int for item in expected_identity)
            or not isinstance(expected_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_sha256) is None):
        raise IntegrityError('Prepared container import identity is invalid')
    reference = dict(size_bytes=expected_identity[2], file_stat=expected_identity)
    try:
        observed = proof(path, context=context)
    except (OSError, ValueError) as error:
        raise IntegrityError('Prepared container import file changed') from error
    if not _matches_retained_file(observed, reference):
        raise IntegrityError('Prepared container import file changed')
    if _file_sha256(path, context=context) != expected_sha256 or proof(path, context=context) != observed:
        raise IntegrityError('Prepared container import file changed')
    return observed


def _fetch_stage_cleanup(staged):
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        staged.parent.rmdir()
    except OSError:
        pass


def _cleanup_verified_fetch_stage(staged_path, identity, *, context=None, work=None, strict_match=False):
    if not isinstance(staged_path, (str, Path)) or not str(staged_path):
        return
    staged = Path(staged_path)
    if work is not None and not (
            staged.is_absolute() and '..' not in staged.parts
            and staged.name == 'file' and staged.parent.name.startswith('.scid-fetch-')
            and staged.is_relative_to(work)):
        return
    if not (staged.exists() or staged.is_symlink()):
        return
    if identity is not None:
        observed = proof(staged, context=context)
        if observed['file_stat'][1] != identity[1] or (
                strict_match and not _matches_retained_file(observed, dict(size_bytes=identity[2], file_stat=identity))):
            raise IntegrityError('Prepared container import staging file changed')
    _fetch_stage_cleanup(staged)


def _fetch_operation_seconds(config):
    # Direct Python imports historically need no managed execution timeout;
    # retain the adapter's finite default while honoring configured collection.
    return config.get('collection_seconds', config.get('max_seconds', 60))


def _publish_fetch_receipt(records, *, destination, source, relative_path, dest_proof, expected_sha256, submission, receipts):
    from . import atomic_files
    atomic_files._sync_directory(destination.parent)
    sequence = len(receipts) + 1
    receipt_path = records.root / 'fetches' / f'{sequence:04d}.json'
    receipt = dict(
        version=3, sequence=sequence, scope=records.config['scope'], submission=submission,
        source=source, path=str(destination), relative_path=relative_path,
        size_bytes=dest_proof['size_bytes'], sha256=expected_sha256, file_stat=list(dest_proof['file_stat']),
    )
    atomic_files.publish_bytes(receipt_path, encoded(receipt), mode=0o400)
    return receipt_path


def _install_container_fetch(
    records, *, staged, destination, source, relative_path,
    staged_identity, expected_sha256, submission, receipts, context,
):
    expected_ref = dict(size_bytes=staged_identity[2], file_stat=staged_identity)
    if not _matches_retained_file(proof(staged, context=context), expected_ref):
        raise IntegrityError('Prepared container import file changed')
    os.link(staged, destination, follow_symlinks=False)
    dest_proof = proof(destination, context=context)
    if not _matches_retained_file(dest_proof, expected_ref):
        raise IntegrityError('Prepared container import file changed')
    receipt_path = _publish_fetch_receipt(
        records, destination=destination, source=source, relative_path=relative_path,
        dest_proof=dest_proof, expected_sha256=expected_sha256, submission=submission, receipts=receipts,
    )
    _cleanup_verified_fetch_stage(staged, staged_identity, context=context)
    return receipt_path


def _recover_container_fetch_body(config, row, *, same_attempt=False, read_only=False):
    from . import experiment_client, storage_policy as storage
    if not isinstance(row, dict) or row.get('command') != 'fetch':
        raise IntegrityError('Container fetch recovery requires a fetch submission record')
    step, submission_ref = row.get('step'), row.get('submission_ref')
    if type(step) is not int or step < 1 or not isinstance(submission_ref, str) or not submission_ref:
        raise IntegrityError('Container fetch recovery requires a valid submission identity')
    submission = dict(step=step, submission_ref=submission_ref)
    facts = experiment_client.load_client_facts(config)
    if facts['work'] is None:
        raise CallerError('Container file fetch requires an assigned task workspace.')
    work = Path(facts['work']).absolute()
    records = Records(config)
    context = storage.Deadline(_fetch_operation_seconds(config))
    source, dest_str = row.get('source_path'), row.get('destination_path')
    identity, expected_sha256 = row.get('staged_file_identity'), row.get('expected_sha256')

    receipts = _fetch_receipts(records)
    matches = [(path, value) for path, value in receipts if value.get('submission') == submission]
    if len(matches) > 1:
        raise IntegrityError('Container import has multiple original receipts')
    if matches:
        receipt_path, receipt = matches[0]
        if (source is not None and receipt['source'] != source
                or dest_str is not None and receipt['path'] != dest_str
                or expected_sha256 is not None and receipt['sha256'] != expected_sha256
                or identity is not None and receipt['file_stat'][1:] != identity[1:]):
            raise IntegrityError('Container import receipt changed its prepared original')
        public_result = dict(
            status='fetched', source=receipt['source'], path=receipt['relative_path'],
            size_bytes=receipt['size_bytes'], sha256=receipt['sha256'],
        )
        if not read_only:
            _cleanup_verified_fetch_stage(row.get('staged_path'), identity, context=context, work=work)
        return public_result, receipt_path

    if row.get('state') == 'completed':
        raise IntegrityError('Sealed fetch submission lost its original receipt')

    if not (isinstance(source, str) and source
            and isinstance(dest_str, str) and dest_str
            and type(identity) is list and len(identity) == 4
            and all(type(item) is int for item in identity)
            and isinstance(expected_sha256, str)
            and re.fullmatch(r'[0-9a-f]{64}', expected_sha256) is not None):
        return None

    dest = Path(dest_str)
    if not dest.is_absolute() or '..' in dest.parts or not dest.is_relative_to(work):
        raise IntegrityError('Container fetch destination escaped its assigned workspace')
    rel_path = dest.relative_to(work).as_posix()
    public_result = dict(status='fetched', source=source, path=rel_path, size_bytes=identity[2], sha256=expected_sha256)

    try:
        st = dest.lstat()
        dest_present = True
    except FileNotFoundError:
        st, dest_present = None, False
    except OSError as error:
        if read_only:
            return None
        raise IntegrityError('Prepared container import file changed') from error

    if dest_present:
        if read_only:
            if not stat.S_ISREG(st.st_mode) or st.st_ino != identity[1]:
                return None
            try:
                _observe_fetch_destination(work, dest, allow_existing=True)
                _fetch_file_matches(dest, identity, expected_sha256, context=context)
            except TimeoutError:
                raise
            except (CallerError, IntegrityError, OSError):
                return None
            return public_result, None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise IntegrityError('Prepared container import file changed')
        _observe_fetch_destination(work, dest, allow_existing=True)
        dest_proof = _fetch_file_matches(dest, identity, expected_sha256, context=context)
        receipt_path = _publish_fetch_receipt(
            records, destination=dest, source=source, relative_path=rel_path,
            dest_proof=dest_proof, expected_sha256=expected_sha256, submission=submission, receipts=receipts,
        )
        _cleanup_verified_fetch_stage(row.get('staged_path'), identity, context=context, work=work, strict_match=True)
        return public_result, receipt_path

    if not same_attempt or read_only:
        return None
    staged_str = row.get('staged_path')
    if not isinstance(staged_str, str) or not staged_str:
        return None
    staged = Path(staged_str)
    if (staged.name != 'file' or not staged.parent.name.startswith('.scid-fetch-')
            or staged.resolve() != staged or not staged.is_relative_to(work)):
        raise IntegrityError('Container fetch staging namespace changed')
    if not staged.exists() and not staged.is_symlink():
        return None
    _fetch_file_matches(staged, identity, expected_sha256, context=context)
    _observe_fetch_destination(work, dest, allow_existing=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    receipt_path = _install_container_fetch(
        records, staged=staged, destination=dest, source=source, relative_path=rel_path,
        staged_identity=identity, expected_sha256=expected_sha256,
        submission=submission, receipts=receipts, context=context,
    )
    return public_result, receipt_path


@_configuration_effect
def _recover_container_fetch_write(config, row, *, same_attempt=False):
    records = Records(config)
    with records.lease():
        return _recover_container_fetch_body(config, row, same_attempt=same_attempt, read_only=False)


def recover_container_fetch(config, row, *, same_attempt=False, read_only=False):
    """Verify or complete one exact staged container fetch from its SQLite ledger row."""
    if read_only:
        if config.get('scope') is not None:
            from .protocol import require_scope
            require_scope(config['scope'])
        return _recover_container_fetch_body(config, row, same_attempt=False, read_only=True)
    return _recover_container_fetch_write(config, row, same_attempt=same_attempt)


@_configuration_effect
def fetch_container_file(config, adapter, source, destination):
    """Prepare durable provenance before exposing a new writable workspace file."""
    from . import atomic_files, experiment_client, storage_policy as storage
    import tempfile
    _require_new_execution(config)
    fetcher = getattr(adapter, 'fetch_file', None)
    if not callable(fetcher):
        raise UnsupportedExecution('Selected executor does not support container file fetch')
    facts = experiment_client.load_client_facts(config)
    if facts['work'] is None:
        raise CallerError('Container file fetch requires an assigned task workspace.')
    work = Path(facts['work']).absolute()
    records = Records(config)
    ctx = _SUBMISSION_LEDGER_CONTEXT.get()
    with records.lease():
        destination = _observe_fetch_destination(work, destination, allow_existing=False)
        rel_path = destination.relative_to(work).as_posix()
        receipts = _fetch_receipts(records)
        if ctx is not None:
            submission = dict(step=ctx.step, submission_ref=ctx.submission_ref)
            if any(value.get('submission') == submission for _, value in receipts):
                raise IntegrityError('Container fetch submission already has a recorded receipt; recover that exact submission')
        else:
            submission = None
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            _observe_fetch_destination(work, destination)
            raise
        stage_root = work / 'work'
        if (stage_root.resolve() != stage_root or not stage_root.is_dir()
                or stage_root.stat().st_dev != destination.parent.stat().st_dev):
            stage_root = destination.parent
        staged = Path(tempfile.mkdtemp(prefix='.scid-fetch-', dir=stage_root)) / 'file'
        staged_committed = False
        staged_identity = None
        expected_sha256 = None
        try:
            try:
                fetched = fetcher(source, staged)
            except (ValueError, OSError) as error:
                raise CallerError(str(error)) from error
            except Exception as error:
                kind = type(error).__name__
                if kind == 'FileMissing':
                    raise CallerError('Container source file does not exist; no import receipt was recorded.') from error
                if kind == 'FileInvalid':
                    raise CallerError('Container source must be an ordinary regular file (not a directory or symlink); no import receipt was recorded.') from error
                if kind == 'FileChanged':
                    raise CallerError('Container source changed during transfer; no import receipt was recorded.') from error
                if kind == 'StorageQuotaExceeded':
                    raise CallerError(str(error)) from error
                if kind == 'BackendError':
                    raise CallerError('Bound container is unavailable for file fetch; no import receipt was recorded.') from error
                raise CallerError('Container file fetch failed; no import receipt was recorded.') from error
            if (not isinstance(fetched, dict) or set(fetched) != {'source', 'path', 'size_bytes', 'sha256'}
                    or fetched['source'] != source or fetched['path'] != str(staged)
                    or type(fetched['size_bytes']) is not int or fetched['size_bytes'] < 0
                    or not isinstance(fetched['sha256'], str)
                    or re.fullmatch(r'[0-9a-f]{64}', fetched['sha256']) is None):
                raise IntegrityError('Fetched file lost its exact import provenance')
            with staged.open('rb') as stream:
                os.fsync(stream.fileno())
            atomic_files._sync_directory(staged.parent)
            atomic_files._sync_directory(stage_root)
            context = storage.Deadline(_fetch_operation_seconds(config))
            original = proof(staged, context=context)
            if original['size_bytes'] != fetched['size_bytes']:
                raise IntegrityError('Fetched file lost its exact import provenance')
            staged_identity = list(original['file_stat'])
            expected_sha256 = fetched['sha256']
            public_result = dict(
                status='fetched', source=source, path=rel_path,
                size_bytes=original['size_bytes'], sha256=expected_sha256,
            )
            staged_ref = dict(
                kind='fetch', source=source, path=str(destination), relative_path=rel_path,
                size_bytes=original['size_bytes'], sha256=expected_sha256, response=public_result,
            )
            if ctx is not None:
                ctx.record_staged_publication(
                    source_path=source, destination_path=str(destination), staged_path=str(staged),
                    staged_file_identity=staged_identity, expected_sha256=expected_sha256, result_ref=staged_ref,
                )
                staged_committed = True
            receipt_path = _install_container_fetch(
                records, staged=staged, destination=destination, source=source, relative_path=rel_path,
                staged_identity=staged_identity, expected_sha256=expected_sha256,
                submission=submission, receipts=receipts, context=context,
            )
            if ctx is not None:
                ctx.record_receipt('fetch', {**staged_ref, 'receipt_path': str(receipt_path), 'proof': proof(receipt_path)})
        except BaseException:
            final = records.root / 'fetches' / f'{len(receipts) + 1:04d}.json'
            final_absent = not final.exists() and not final.is_symlink()
            if ctx is None and final_absent:
                if staged_identity is not None and destination.exists() and not destination.is_symlink():
                    try:
                        _fetch_file_matches(
                            destination, staged_identity, expected_sha256,
                            context=storage.Deadline(_fetch_operation_seconds(config)),
                        )
                        destination.unlink()
                        atomic_files._sync_directory(destination.parent)
                    except (OSError, ValueError, IntegrityError):
                        pass
            if not staged_committed or (ctx is None and final_absent):
                _fetch_stage_cleanup(staged)
            raise
    return public_result


def _cli_parser(*,configuration=True):
    parser=_CallerArgumentParser(prog='exp',description=__doc__)
    if configuration:parser.add_argument('--config',type=Path,required=True)
    sub=parser.add_subparsers(dest='command',required=True)
    run=sub.add_parser('run');payload=run.add_mutually_exclusive_group(required=True)
    payload.add_argument('--script',type=Path,help='Task-relative script path, independent of --experiment-dir');payload.add_argument('--payload',type=Path)
    run.add_argument('--probe',action='store_true',
        help='Diagnostic-only run of a single --script on a supported executor. Returns stdout/stderr only. '
        f'Default {PROBE_DEFAULT_TIMEOUT_SECONDS}s for W/E and A consultations; {REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS}s for A delivery review. '
        'Override with --timeout-seconds N, bounded by executor max_seconds and the research deadline. '
        'A delivery review requires --candidate; extraction and consultation probes omit it. Omit directory, mechanism and result declarations')
    run.add_argument('--candidate',help='A delivery review probe only. Exact full frozen candidate ref, read-only at ../candidate')
    run.add_argument('--code-dir',type=Path,help='Current W freezes this code/<branch> subtree, including helpers')
    run.add_argument('--experiment-dir',type=Path,help='Current W on Local only. Independent experiments/<name> runtime directory, created if absent')
    choice=run.add_mutually_exclusive_group();choice.add_argument('--parent-plan');choice.add_argument('--new-plan',action='store_true')
    run.add_argument('--change-intent')
    run.add_argument('--timeout-seconds',type=_positive_timeout_seconds,
        help='Positive integer execution limit on supported executors, capped by max_seconds and research deadline. '
        'Measured from original dispatch. Query and resume never reset it. --wait-seconds controls early receipt only')
    run.add_argument('--register',action='append',default=[],help='Retain and register artifacts/<path> as candidate')
    run.add_argument('--retain',action='append',default=[],help='Retain artifacts/<path> output only')
    run.add_argument('--candidate-label',help='Label for one --register candidate')
    run.add_argument('--candidate-metric',help='Observed result.json metric NAME for one --register candidate. Bind multiple candidates in result.json')
    run.add_argument('--metric',action='append',default=[],help='Static NAME=VALUE declaration recorded as cli_declared. Write measurements to result.json')
    research_choice=run.add_mutually_exclusive_group()
    research_choice.add_argument('--mechanism',help='Existing mechanism_ref or frozen catalog number')
    research_choice.add_argument('--research',action=_ResearchFileArgument,help=RESEARCH_FILE_HELP)
    research_choice.add_argument('--declare',help='Declare mechanism (auto-prefixed wNNN.); needs --question')
    research_choice.add_argument('--revise',help='Revise mechanism_ref; needs --question')
    research_choice.add_argument('--merge',help='Merge into new mechanism; needs --from and --question')
    research_choice.add_argument('--resume',help='Resume retired mechanism_ref')
    run.add_argument('--from',dest='predecessors',action='append',default=[],help='Predecessor ref for --merge')
    run.add_argument('--question',help='Question for --declare/--revise/--merge or --mechanism (with --mechanism, --criterion is also required)')
    run.add_argument('--criterion',help='Change criterion for --question (required when updating --mechanism with --question)')
    run.add_argument('--exploration',action='store_true',help='Mark mechanism exploratory')
    run.add_argument('arguments',nargs=argparse.REMAINDER,help='Pass script arguments as argv after -- on supported executors')
    sub.add_parser('lineage-status')
    declarations=sub.add_parser('research-declare',help='Register or evolve W mechanism identities in one line without submitting an experiment')
    declare_source=declarations.add_mutually_exclusive_group(required=True)
    declare_source.add_argument('--research',action=_ResearchFileArgument,help=RESEARCH_FILE_HELP)
    declare_source.add_argument('--declare',help='One-line mechanism declaration (short name auto-prefixed with wNNN. or exact ref); requires --question')
    declare_source.add_argument('--revise',help='One-line revision of an existing mechanism_ref; requires --question')
    declare_source.add_argument('--merge',help='One-line merge into a new mechanism (short name auto-prefixed with wNNN.); requires --from and --question')
    declare_source.add_argument('--retire',help='One-line retirement of an existing mechanism_ref')
    declare_source.add_argument('--resume',help='One-line resume of a retired mechanism_ref')
    declarations.add_argument('--from',dest='predecessors',action='append',default=[],help='Predecessor mechanism_ref for --merge (repeatable)')
    declarations.add_argument('--question',help='Mechanism question paired with --declare/--revise/--merge')
    declarations.add_argument('--criterion',help='Optional change criterion paired with --question')
    declarations.add_argument('--exploration',action='store_true',help='Mark a --declare/--revise/--merge mechanism as exploratory')
    reg=sub.add_parser('register',help='Post-hoc register an already retained output of a completed call as a delivery candidate without rerunning')
    reg.add_argument('--call-id',required=True,help='Exact call_id or short handle such as C001')
    reg.add_argument('--artifact',required=True,help='Retained output path artifacts/<name> from that completed call')
    reg.add_argument('--label',help='Optional scientific candidate label')
    reg.add_argument('--metric',help='Optional finite declared metric name from that call')
    fetch_cmd=sub.add_parser('fetch',help='Import one regular public container file as a new workspace code/ or work/imports/ file with provenance')
    fetch_cmd.add_argument('--source',required=True,help='Absolute POSIX path inside the bound task container')
    fetch_cmd.add_argument('--to',type=Path,required=True,help='New ordinary file inside assigned workspace code/ or work/imports/; existing files are never replaced')
    memo_cmd=sub.add_parser('memo',help='Record one immutable scientific memory entry via CLI instead of hand-writing research_memory JSON')
    memo_cmd.add_argument('--kind',required=True,choices=sorted(_MEMO_KINDS),help='finding, negative, open, or next')
    memo_cmd.add_argument('--text',required=True,help='Concise scientific statement or next-step rationale')
    memo_cmd.add_argument('--ref',action='append',default=[],
        help='Cite one exact file per --ref, such as C001, C001/artifacts/<name>, artifacts/<name> '
        'or inputs/<path>. Required for finding, negative and open. You may create artifacts/<name> '
        'after recording. pending_seal means evidence binding is checked at seal time.')
    memo_cmd.add_argument('--applicability',help='Tested scope (required when --kind negative)')
    memo_cmd.add_argument('--action',help='Next-step action label (optional when --kind next)')
    memo_cmd.add_argument('--question',help='Optional overall research question update')
    memo_cmd.add_argument('--supersedes',help='Optional prior memo ID such as M001 to supersede')
    note=sub.add_parser('note',help='Optionally persist a W-authored interpretation after reading an original run or collect result; grants no execution or qualification')
    note.add_argument('--call-id',required=True,help='Exact call_id or short handle such as C001')
    note.add_argument('--note-id',required=True)
    note.add_argument('--note-file',type=Path,required=True,help='Ordinary task UTF-8 text or JSON file; exact original bytes are retained')
    note.add_argument('--supersedes',help='Exact prior note-id for a revision; old originals remain available')
    compile_command = sub.add_parser('compile', help='Optional local compilation of scientific slots; grants no execution')
    compile_command.add_argument('--implementation', type=Path, required=True)
    compile_command.add_argument('--scientific-files', type=Path, required=True, help='JSON slot-name to listed scientific input alias map; {} for self-contained sources')
    compile_command.add_argument('--output', type=Path, required=True, help='New package under this task artifacts/')
    capabilities=sub.add_parser('capabilities',help='Read compact declared public input contracts and lifecycle support')
    capabilities.add_argument('--start',type=int,default=0)
    describe=sub.add_parser('describe',help='Copy one complete declared public contract to an explicit new file')
    describe.add_argument('--key',required=True);describe.add_argument('--output',type=Path,required=True)
    describe.add_argument('--metadata',action='store_true',help='Copy complete public contract metadata instead of its content')
    for name in ('query','lookup','collect','cancel','reconcile','retire'):
        item=sub.add_parser(name,**(dict(help='Freeze the same original terminal facts using query and declared collection; never submit a new execution.') if name=='reconcile' else {}))
        item.add_argument('--call-id',required=True,help='Exact call_id or short handle such as C001')
    return parser,sub


def cli_help(command=None):
    parser,commands=_cli_parser(configuration=False)
    if command is not None:
        if command not in commands.choices:raise CallerError('Choose an existing command with exp help.')
        parser=commands.choices[command]
    result=dict(status='help',usage=parser.format_help(),
        note='Write ordinary science files, then use the declared command. Control retains originals; never repeat an unknown call.')
    if command in {'run','research-declare'}:
        question=dict(question='<what this experiment should learn>',change_criterion='<what result changes your next step>')
        result['research_file']=dict(
            path='work/research.json',
            format='Prefer one-line flags for individual declarations. For batches, pass a file path to --research, never inline JSON. '
                'A run requires mechanism_ref and experiment_question with nonempty question and change_criterion. '
                'Declarations default to []. Run with exp run --script code/<entry> --research work/research.json. '
                'Declarations alone use exp research-declare --research work/research.json.',
            identity='Replace the example w001. prefix with your current W prefix for new declare/merge IDs. '
                'Use an ASCII letter first, then ASCII letters, digits, underscores or hyphens. '
                'Revise, retire and resume use exact existing refs. Merge retires its nonempty, distinct existing predecessors. '
                'Select a mechanism active after declarations.',
            example=dict(declarations=[dict(action='declare',mechanism_ref='w001.m1',question='<mechanism question>')],
                mechanism_ref='w001.m1',experiment_question=question),
            question_update=dict(mechanism_ref='w001.m1',experiment_question=question),
            questions='question_update changes the experiment question. To change the mechanism question, revise its declaration. '
                'This clears its saved experiment question unless replaced.',
            declaration_rows=[
                dict(action='revise',mechanism_ref='w001.m1',question='<revised mechanism question>'),
                dict(action='merge',mechanism_ref='w001.merged',question='<combined mechanism question>',
                    predecessors=['w001.m1','w001.m2']),
                dict(action='retire',mechanism_ref='w001.m1'),dict(action='resume',mechanism_ref='w001.m1')],
            rows='Put these rows in declarations. Declare, revise and merge require question. '
                'Optional exploration is boolean and defaults to false for those actions. Omitted predecessors keep the prior list. '
                'Rows may include experiment_question. Use each mechanism_ref at most once per list.')
    return result


def main(argv=None):
    # -m runs this file as __main__; registered factories import its canonical name.
    from . import breadth, feedback, protocol, experiments as common
    parser,_=_cli_parser()
    try:args=parser.parse_args(argv)
    except CallerError as error:
        _report_diagnostic(error)
        print(json.dumps(caller_feedback(error),allow_nan=False));return 2
    args.config=args.config.absolute()
    try:args.config.lstat()
    except FileNotFoundError as error:
        _report_diagnostic(error)
        result=caller_feedback(CallerError('Configuration client is missing. From the assigned task use --config work/experiment-config.json or exp help; do not recreate control configuration.',error='config_not_found'))
        print(json.dumps(result,allow_nan=False,separators=(',',':')));return 2
    except OSError as error:
        _report_diagnostic(error)
        print(json.dumps(dict(status='integrity_error',note='Configuration client cannot be read; preserve its original and report the unavailable input.'),allow_nan=False));return 3
    owner_lease = ExitStack();feedback_config=None;accepted_call_id=None;original_operation_started=True
    original_integrity_failure=False
    accepted=None;observed=None;feedback_work=None;registered_view=None;current_candidate_refs={}
    try:
        config=json.loads(read(args.config.absolute()))
        if isinstance(config,dict) and 'worker_view_version' in config and 'scope' not in config:
            from . import experiment_client
            config=experiment_client.resolve(args.config,config)
        feedback_config=config
        protocol.require_scope(config.get('scope'))
        _review_probe_command(config,args)
        _extract_probe_command(config,args)
        owner_lease.enter_context(instance_owner.lease_for_configuration(config))
        if args.command=='register':
            result=publish_registration(config,call_id=args.call_id,artifact=args.artifact,
                label=args.label,metric=args.metric)
            print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')));return 0
        if args.command=='memo':
            result=publish_memo(config,kind=args.kind,text=args.text,refs=args.ref,
                applicability=args.applicability,action=args.action,question=args.question,supersedes=args.supersedes)
            print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')));return 0
        if args.command in {'query','lookup','collect','cancel','reconcile','retire'}:
            # Establish the original before local capability/loading preflight.
            # Only entering the provider operation can make its reply uncertain.
            args.call_id=resolve_call_id(Records(config),args.call_id)
            try:accepted=Records(config).accepted(args.call_id)
            except (json.JSONDecodeError,UnicodeDecodeError) as error:
                raise IntegrityError('Accepted execution binding is malformed') from error
            accepted_call_id=args.call_id
            original_operation_started=False
        if args.command=='note':
            from . import research_notes, experiment_client, contracts as c
            # Resolve diagnostic identity before opening scientific originals.
            # Format/path corrections concern this note request only.
            args.call_id=resolve_call_id(Records(config),args.call_id)
            if args.call_id.startswith('probe-'):
                raise CallerError('Debug probes retain logs only; attach research notes to a scientific experiment call.')
            try:accepted_note=Records(config).accepted(args.call_id)
            except (json.JSONDecodeError,UnicodeDecodeError) as error:
                raise IntegrityError('Accepted execution binding is malformed') from error
            facts=experiment_client.load_input_facts(config, args.note_file)
            try:
                reference=experiment_client._observe_input_reference(config,args.note_file,facts=facts)
            except (FileNotFoundError,IsADirectoryError):
                raise CallerError('Write the optional note to an ordinary task file, then retry exp note with its exact note-id.',error='note_file_required') from None
            with c.record_writer(Path(config['record_dir'])):
                result=research_notes.publish(config,accepted=accepted_note,note_id=args.note_id,
                    source=Path(reference['path']),supersedes=args.supersedes,facts=facts)
            print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')));return 0
        if args.command=='research-declare':
            from . import worker_research, experiment_client, storage_policy as storage
            if not worker_research.enabled(config) or config.get('scope',{}).get('role')!='W':
                raise CallerError('Live declarations require the frozen W-first strategy and exact W task scope')
            _require_new_execution(config)
            if args.research is not None:
                if any((args.question is not None,args.criterion is not None,args.exploration,bool(args.predecessors))):
                    raise CallerError('Use either --research or one-line mechanism flags, not both.')
                facts=experiment_client.load_input_facts(config, args.research)
                reference=_research_input_reference(config,args.research,facts=facts)
                raw=read(reference['path'],MAX_BYTES)
                try:declared=worker_research.request(json.loads(raw),batch=False)
                except (ValueError,TypeError,KeyError) as error:raise CallerError(str(error)) from error
            else:
                declared=_build_cli_research_request(config,declare=args.declare,revise=args.revise,merge=args.merge,
                    predecessors=args.predecessors,retire=args.retire,resume=args.resume,question=args.question,
                    criterion=args.criterion,exploration=args.exploration,batch=False)
            records=Records(config)
            with records.admission_lease(context=storage.Deadline(config['max_seconds'])):
                review=review_status(config)
                if review['requested'] and review['enforced']:raise _AdmissionReviewRequired(review['reason'])
                previous=worker_research.load(config,recover=True)
                current=worker_research.declare(config,previous,declared)
                result=dict(status='research_declared',accepted=False,research=worker_research.project(current))
                selected=declared.get('mechanism_ref')
                if selected is None and len(declared.get('declarations',[]))==1:
                    selected=declared['declarations'][0]['mechanism_ref']
                if selected in current['mechanisms'] and current['mechanisms'][selected]['status']=='active':
                    result['mechanism_ref']=selected
                rev_path=Path(config['record_dir'])/'research'/f'{current["revision"]:06d}.json'
                ctx=_SUBMISSION_LEDGER_CONTEXT.get()
                if current!=previous:
                    worker_research.validate_state(current,config['scope'])
                    if ctx is not None:
                        result_ref=dict(
                            kind='research-declare',
                            path=str(rev_path),
                            revision=current['revision'],
                            noop=False,
                            response=result,
                        )
                        _publish_staged_metadata(rev_path,encoded(current),kind='research-declare',result_ref=result_ref)
                        worker_research._publish_head(config,current,rev_path)
                    else:
                        worker_research.publish(config,previous,current)
                elif ctx is not None:
                    existing_rev_path=rev_path if rev_path.exists() and not rev_path.is_symlink() else None
                    if existing_rev_path is not None:
                        existing_proof=proof(existing_rev_path)
                        existing_digest=_file_sha256(existing_rev_path)
                        dest_str=str(existing_rev_path)
                        file_identity=list(existing_proof['file_stat'])
                    else:
                        dest_str=None
                        file_identity=None
                        existing_digest=None
                    result_ref=dict(
                        kind='research-declare',
                        path=dest_str,
                        revision=current['revision'],
                        noop=True,
                        response=result,
                    )
                    ctx.record_staged_publication(
                        destination_path=dest_str,
                        staged_path=None,
                        staged_file_identity=file_identity,
                        expected_sha256=existing_digest,
                        result_ref=result_ref,
                    )
                    ctx.record_receipt('research-declare',result_ref)
                records.research_status(current)
            print(json.dumps(result,allow_nan=False,separators=(',',':')))
            return 0
        adapter=load(config,path=args.config)
        if args.command=='fetch':
            result=fetch_container_file(config,adapter,args.source,args.to)
            print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')));return 0
        if args.command in {'capabilities','describe'}:
            frozen_declared=_public_capabilities(adapter)
            frozen=config['execution_interface'].get('public_capabilities')
            if frozen is not None and frozen_declared!=frozen:raise IntegrityError('Frozen public execution contract changed')
            worker_contracts=_worker_capabilities(adapter)
            declared=[_capability_view(item) for item in worker_contracts]
            if args.command=='capabilities':
                if not 0<=args.start<=len(declared):raise ValueError('Exact capability continuation position required')
                result=dict(executor=config['execution_interface']['executor'],lifecycle=config['execution_interface']['capabilities'],contracts=[])
                for item in declared[args.start:]:
                    compact=dict(item)
                    if len(encoded(compact))>8000:compact['public_summary']=dict(view_status='details_omitted')
                    if len(encoded(compact))>8000:
                        compact={key:item[key] for key in ('key','kind','schema_id','media_type','payload_schema_version')}
                        compact['metadata_view_status']='details_omitted; describe --metadata'
                    if len(encoded(dict(result,contracts=[*result['contracts'],compact])))>14_000:break
                    result['contracts'].append(compact)
                position=args.start+len(result['contracts'])
                result.update(start=args.start,omitted_count=len(declared)-len(result['contracts']),
                    next_start=position if position<len(declared) else None)
                result['read_contract']='describe --key <key> --output <new scratch file>; add --metadata for full public metadata'
            else:
                items=[item for item in worker_contracts if item.key==args.key]
                if len(items)!=1:raise UnsupportedExecution('Exact declared public capability key unavailable')
                item=items[0];expected=next(row for row in declared if row['key']==args.key)
                # Recheck the producer's public bytes without changing the frozen
                # complete host-capability equality above.
                if items != [row for row in _worker_capabilities(adapter) if row.key==args.key]:
                    raise IntegrityError('Public execution contract changed while reading')
                output=args.output.absolute()
                if output.resolve()!=output or not output.parent.is_dir():raise IntegrityError('Exact new public contract output path required')
                with output.open('xb') as stream:
                    stream.write(encoded(expected) if args.metadata else item.content);stream.flush();os.fsync(stream.fileno())
                result=dict(key=item.key,contract=dict(path=str(output),size_bytes=output.stat().st_size),kind='public_metadata' if args.metadata else 'public_contract')
            code=0
        elif args.command=='compile':
            from . import experiment_client
            if '\0' in os.fspath(args.scientific_files):raise CallerError('Scientific-files path cannot contain NUL bytes.')
            client_facts=experiment_client.load_input_facts(config, args.scientific_files)
            aliases=experiment_client._observe_input_reference(config,args.scientific_files,facts=client_facts)
            try:alias_map=json.loads(read(aliases['path']))
            except json.JSONDecodeError as error:
                raise CallerError(f'Scientific-files JSON is invalid at line {error.lineno}, column {error.colno}: {error.msg}.') from error
            result=_compile_implementation(config,adapter,args.implementation,alias_map,args.output,client_facts=client_facts)
            result={key:result[key] for key in ('status','path','qualification') if key in result}
            code=0
        elif args.command=='run':
            from . import experiment_client
            if args.candidate is not None and not (config.get('review_probe_only') is True and args.probe):
                raise CallerError('--candidate is available only for delivery review --probe.')
            if args.code_dir is not None and args.script is None:
                raise CallerError('--code-dir requires --script selecting an entry inside that code/<branch> subtree.')
            client_facts=experiment_client.load_input_facts(config, args.script or args.payload, args.research)
            review_candidate=(_review_probe_candidate(client_facts,args.candidate)
                if config.get('review_probe_only') is True else None)
            mechanism=args.mechanism
            if args.research is not None:
                from . import worker_research, experiment_client
                if any((args.question is not None,args.criterion is not None,args.exploration,bool(args.predecessors))):
                    raise CallerError('Use either --research or one-line mechanism flags, not both.')
                if not worker_research.enabled(config):raise CallerError('Live experiment declarations require the frozen W-first strategy')
                reference=_research_input_reference(config,args.research,facts=client_facts)
                raw=read(reference['path'],MAX_BYTES)
                try:mechanism=worker_research.request(json.loads(raw))
                except (ValueError,TypeError,KeyError) as error:raise CallerError(str(error)) from error
            elif any((args.declare is not None,args.revise is not None,args.merge is not None,
                    args.resume is not None,args.question is not None,args.criterion is not None,
                    args.exploration,bool(args.predecessors))):
                mechanism=_build_cli_research_request(config,declare=args.declare,revise=args.revise,
                    merge=args.merge,predecessors=args.predecessors,resume=args.resume,mechanism=args.mechanism,
                    question=args.question,criterion=args.criterion,exploration=args.exploration,batch=True)
            result_declaration=_build_cli_result_declaration(registers=args.register,retains=args.retain,
                metrics=args.metric,label=args.candidate_label,candidate_metric=args.candidate_metric)
            if args.probe and args.script is None:
                raise CallerError('--probe requires --script.')
            arguments=args.arguments[1:] if args.arguments[:1]==['--'] else args.arguments
            options=dict(arguments=arguments)
            if args.experiment_dir is not None:options['experiment_directory']=str(args.experiment_dir.absolute())
            if args.timeout_seconds is not None:options['timeout_seconds']=args.timeout_seconds
            if result_declaration is not None:options['result_declaration']=result_declaration
            parent=args.parent_plan
            from .local_experiments import LocalExecution
            local_parent_unused=(type(adapter) is LocalExecution
                and config['execution_interface']['executor']=='local_execution:command')
            if parent is not None and not local_parent_unused and instance_owner.configuration_root(config) is not None:
                from . import candidate_refs,contracts as c
                root=instance_owner.configuration_root(config)
                job=c.read(c.regular(root/'jobs'/f'{config["scope"]["step"]:03d}.json'))
                try:parent=candidate_refs.resolve_reference(root,job,parent)
                except ValueError as error:
                    if isinstance(error,(IntegrityError,common.IntegrityError)):raise
                    raise CallerError('The --parent-plan reference does not select a listed candidate; choose its exact candidate reference.') from error
            result=_dispatch_script(config,args.script or args.payload,parent=parent,new=args.new_plan,change=args.change_intent,mechanism=mechanism,
                command_options=options if len(options)>1 or arguments else None,
                code_directory=args.code_dir,debug_probe=args.probe,review_probe_candidate=review_candidate,client_facts=client_facts)
            observation=None
            if isinstance(result.get('call_id'),str):
                call_id=result['call_id'];records=Records(config)
                if not ID.fullmatch(call_id) or call_id in {'.','..'}:
                    raise IntegrityError('Execution response changed its exact original call identity')
                approval=result.get('status')=='authorization_required'
                if approval:
                    from . import execution_authority,qualification as q
                    root,job,intent=execution_authority._host_context(config)
                    request_ref=result.get('authorization_request')
                    if not isinstance(request_ref,dict) or not isinstance(request_ref.get('path'),str):
                        raise IntegrityError('Execution approval response has no original request')
                    request,actual=execution_authority.request(root,Path(request_ref['path']).parent.name)
                    if (request_ref!=actual or request.get('call_id')!=call_id
                            or request.get('job')!=q._ref(root,root/'jobs'/f'{job["step"]:03d}.json')
                            or request.get('native_intent')!=intent):
                        raise IntegrityError('Execution approval response escaped its original task and call')
                directory=records.root/'calls'/call_id
                if directory.resolve()!=directory:
                    raise IntegrityError('Execution response call namespace changed')
                preaccept_unknown=False
                if result.get('status')=='unknown' and not directory.exists():
                    from . import preparation_recovery,experiment_client,storage_policy as storage
                    root=experiment_client.root_for_configuration(config,allow_standalone=True)
                    if root is not None:
                        preaccept_unknown=any(row['call_id']==call_id and not row['resolved']
                            for row in preparation_recovery.retained_preparations(root,records.root,context=storage.Deadline(65)))
                if not (approval or preaccept_unknown) or directory.exists():
                    accepted_call_id=call_id
                    try:accepted=records.accepted(call_id)
                    except (json.JSONDecodeError,UnicodeDecodeError) as error:
                        raise IntegrityError('Accepted execution binding is malformed') from error
                    observation=records.directory(call_id)/'execution-observation.json'
            if observation is not None and observation.exists() and result.get('status')!='integrity_error':
                observed=json.loads(read(observation))
                verify_observation(observed,lambda item:Path(item['path']),interface=config['execution_interface'])
                result=scientific_result(config,accepted,result,observed)
            elif result.get('status')=='known_not_started' and result.get('accepted') is False:
                result={key:result[key] for key in ('status','accepted','call_id','error','note') if key in result}
            elif result.get('accepted') is True and result.get('status') in {'unknown','integrity_error','unavailable','review_required'}:pass
            else:result=adapter.public_result(result)
            if local_parent_unused and (args.parent_plan is not None or args.change_intent is not None):
                result=dict(result,note=' '.join(item for item in (result.get('note'),'Local execution ignores --parent-plan and --change-intent; no candidate parent or change semantics are declared.') if item))
            result=_run_view(result)
            code={'known_success':0,'known_failed':1}.get(result['status'],2)
        elif args.command=='lineage-status':
            result=progress(config)
            optional={'candidate_id','evaluation_key','metric','direction','wall_seconds','parent_candidate'}
            result['calls']=[{key:value for key,value in row.items() if value is not None or key not in optional}
                for row in result['calls']]
            code=0
        elif args.command=='retire':
            accepted_call_id=args.call_id
            config,adapter=original_adapter(config,args.call_id,'retire')
            accepted_call_id=args.call_id
            ctx=_SUBMISSION_LEDGER_CONTEXT.get()
            if ctx is not None:ctx.bind_call(args.call_id)
            original_operation_started=True
            result=retire_original(config,adapter,args.call_id)
            result={key:result[key] for key in ('call_id','status','note','resource_accounting') if key in result}
            if isinstance(result.get('resource_accounting'),dict):result['resource_accounting']=_accounting_view(result['resource_accounting'])
            code=0 if result.get('status')=='not_submitted' else 2
        else:
            accepted_call_id=args.call_id
            capability='lookup_submission' if args.command=='lookup' else 'query' if args.command in {'query','reconcile'} else args.command
            if not getattr(lifecycle_capabilities(adapter),capability):
                raise UnsupportedExecution('Requested original execution operation unavailable')
            config,adapter=original_adapter(config,args.call_id,capability)
            accepted_call_id=args.call_id
            if args.command=='collect':
                from . import storage_policy as storage
                operation_context=storage.Deadline(collection_operation_seconds(config))
                storage.check(operation_context)
            ctx=_SUBMISSION_LEDGER_CONTEXT.get()
            if ctx is not None:ctx.bind_call(args.call_id)
            original_operation_started=True
            if args.command=='query':result=adapter.status_details(args.call_id)
            elif args.command=='reconcile':
                observed=reconcile_saved_observation(config,adapter,args.call_id)
                details={}
                if observed is None:
                    submission=Records(config).directory(args.call_id)/'submission.json'
                    if not submission.exists() and not submission.is_symlink():
                        details=dict(state='unknown',public_error=dict(code='submission_binding_missing',
                            diagnostic='The original call has no exact submission receipt binding an external execution; its state is unverified.'))
                    else:
                        details=adapter.status_details(args.call_id)
                        observed=record_observation(config,adapter,args.call_id,status_details=details)
                from . import replay_check
                replay_check.complete(config, adapter, args.call_id, observed)
                _cleanup_terminal_code_export(config,args.call_id,observed)
                state=execution_status(details.get('state'))
                pending=state in PENDING_EXECUTION_STATES
                result=dict(call_id=args.call_id,status=observed['status'] if observed is not None else state if pending else 'unknown',
                    **(dict(native_state=observed['native_state']) if observed is not None and 'native_state' in observed else {}),
                    note='Original terminal observation frozen; no new submission.' if observed is not None else 'Original accepted execution is '+state+'.' if pending else 'Original execution has no verified terminal observation.',
                    **(dict(public_error=details['public_error']) if details.get('public_error') is not None else
                       dict(public_error=observed['public_result']['public_error']) if observed is not None and observed.get('public_result',{}).get('public_error') is not None else {}))
            elif args.command=='lookup':
                records=Records(config)
                descriptor=LocalFileDescriptor.model_validate(accepted['prepared'])
                found=adapter.lookup_submission(descriptor)
                if found is None:result=dict(state='unknown',call_id=args.call_id,
                    public_error=dict(code='submission_lookup_unresolved',diagnostic='Original submission lookup found no confirmed external execution; absence does not prove non-submission.'))
                else:
                    records.bind_external(args.call_id,*found)
                    result=adapter.status_details(args.call_id)
            elif args.command=='collect':
                descriptors=_collect_descriptors(adapter,args.call_id)
                storage.check(operation_context)
                result=dict(status='collected',outputs=[item.model_dump(mode='json') for item in descriptors])
            else:result=dict(status=adapter.cancel_original(args.call_id))
            if args.command=='collect':
                cached=(Records(config).directory(args.call_id)/'execution-observation.json').exists()
                if cached:
                    observed=reconcile_saved_observation(config,adapter,args.call_id,operation_context=operation_context)
                else:
                    observed=record_observation(config,adapter,args.call_id,collected=descriptors,
                        operation_context=operation_context)
                if observed is None:raise IntegrityError('Collected execution has no verified terminal observation')
                if instance_owner.configuration_root(config) is not None:
                    result=_collected_view(config,args.call_id,observed,adapter,operation_context=operation_context)
                public=observed.get('public_result',{})
                if 'timeout_seconds' in public:
                    result['call_id']=args.call_id
                    result.update({key:public[key] for key in
                        ('timeout_seconds','terminal_reason','elapsed_seconds','returncode','public_error') if key in public})
            elif args.command in {'query','lookup'} and execution_status(result.get('state')) in {'known_success','known_failed'}:
                if (Records(config).directory(args.call_id)/'execution-observation.json').exists():
                    observed=reconcile_saved_observation(config,adapter,args.call_id)
            if args.command in {'query','lookup'}:result=_status_view(result)
            code=2 if args.command=='reconcile' and result['status'] not in {'known_success','known_failed'} else 0
        current_candidate_refs={}
        terminal_status=(observed['status'] if observed is not None else execution_status(result.get('state',result.get('status'))))
        if accepted is not None and accepted.get('debug_probe') is True:result['debug_probe']=True
        requested=(accepted.get('result_declaration') or {}).get('candidates', []) if accepted is not None else []
        if accepted is not None and (observed is not None or requested and terminal_status in {'known_success','known_failed'}):
            directory=Records(config).directory(accepted['call_id'])
            registrations=call_registrations(directory,call_id=accepted['call_id'],scope=accepted['scope'])
            completed_path=directory/'completed.json'
            completed=json.loads(read(completed_path)) if completed_path.exists() else None
            current_candidate_refs=_current_call_candidate_references(config,accepted,completed,registrations=registrations)
            if observed is not None and registrations and completed is not None:
                registered_view=_registered_candidate_view(accepted,completed,
                    observed.get('scientific_outputs',observed.get('outputs',[])),
                    status=observed['status'],registrations=registrations)
            registration=_requested_registration(accepted,completed,status=terminal_status)
            if registration is not None:
                result=dict(result,registration=registration,execution_status=terminal_status)
                if completed is not None and 'returncode' in completed:result.setdefault('returncode',completed['returncode'])
                if args.command=='run' and registration['status']=='incomplete':code=1
        result=_candidate_view(config,result,candidate_references=current_candidate_refs)
        call_id = result.get('call_id', getattr(args, 'call_id', None))
        if call_id is not None and 'engineering_check' not in result:
            from . import replay_check
            result['engineering_check'] = replay_check.public(config, call_id)
        from . import experiment_client,contracts as c
        root=experiment_client.root_for_configuration(feedback_config,allow_standalone=True)
        work=c.workspace(root,feedback_config['scope']['step']) if root is not None else Path(feedback_config['record_dir']).parent.parent
        feedback_work=work if root is not None else None
        result['feedback']=dict(version=1,budget=feedback.budget_hint(work),
            review=review_feedback(feedback_config))
    except (_AdmissionBudgetRefused,common._AdmissionBudgetRefused) as error:
        _report_diagnostic(error)
        if args.command=='run' and accepted_call_id is None:
            result=dict(status=error.status,reason=error.reason,accepted=False,
                note=('The shared budget refused this new execution.' if error.status=='budget_exhausted'
                    else 'Shared usage is unknown; new execution is unavailable.'))
            code=2
        else:
            result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
                dict(status='unknown',note=_diagnostic(error,'Execution provider outcome is unknown; reconcile the original call and never repeat submission',config=feedback_config)))
            code=3
    except (_AdmissionReviewRequired,common._AdmissionReviewRequired) as error:
        _report_diagnostic(error)
        if accepted_call_id is None and args.command=='run' and str(error) in {'worker_progress_review_due','worker_direction_review_due',
                'worker_context_review_due','worker_context_observation_unknown'}:
            result=dict(status='review_required',reason=str(error),accepted=False,
                note='Independent A assessment is due before new scientific execution.')
        else:
            result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
                dict(status='review_required',reason=_diagnostic(error,'Original execution review required; request the declared review before continuing',config=feedback_config),accepted=False))
        code=2
    except (_AdmissionOpportunityRequired,common._AdmissionOpportunityRequired) as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='unresolved',accepted=False,reason=error.reason,
                available_mechanisms=error.available_mechanisms,
                note=_diagnostic(error,breadth._REFUSALS.get(error.reason,
                    'Choose an available authorized H mechanism before another request'),config=feedback_config)))
        code=2
    except (ReviewRequired,common.ReviewRequired,breadth.OpportunityRequired) as error:
        _report_diagnostic(error)
        if accepted_call_id is None and args.command=='run' and str(error) in {'worker_progress_review_due','worker_direction_review_due',
                'worker_context_review_due','worker_context_observation_unknown'}:
            result=dict(status='review_required',reason=str(error),accepted=False,
                note='Independent A assessment is due before new scientific execution.')
            code=2
        else:
            result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
                dict(status='unknown',note=_diagnostic(error,'Execution provider outcome is unknown; reconcile the original call and never repeat submission',config=feedback_config)))
            code=3
    except (ConcurrentExecution,common.ConcurrentExecution) as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='unknown',note=_diagnostic(error,'Execution preparation outcome is unknown; preserve the original preparation without replay',config=feedback_config)))
        code=2
    except (IntegrityError,common.IntegrityError,feedback.history.ObserverIntegrityError) as error:
        original_integrity_failure=True
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='integrity_error',note=_diagnostic(error,'Execution original integrity check failed; preserve originals and report this call',config=feedback_config)))
        code=3
    except OSError as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='integrity_error',note=_diagnostic(error,'Execution original cannot be read; preserve originals and report the unavailable input',config=feedback_config)))
        code=3
    except (CommandOptionsError,common.CommandOptionsError) as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            caller_feedback(CallerError(_diagnostic(error,'Requested command options are unavailable',config=feedback_config,detail=True))))
        code=2
    except (CallerError,common.CallerError) as error:
        _report_diagnostic(error)
        result=_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else caller_feedback(error)
        code=2
    except protocol.UnsupportedProtocol as error:
        result=dict(status='error',code=error.code,error=error.code,note=str(error))
        code=2
    except ValueError as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='unavailable' if isinstance(error,(UnsupportedExecution,common.UnsupportedExecution)) else 'unresolved',note=_diagnostic(error,'Execution request could not be resolved; check declared inputs and preserve any original call',config=feedback_config)))
        code=2
    except Exception as error:
        _report_diagnostic(error)
        result=(_accepted_failure(feedback_config,accepted_call_id,error,args.command,operation_started=original_operation_started) if accepted_call_id is not None else
            dict(status='unknown',note=_diagnostic(error,'Execution provider outcome is unknown; reconcile the original call and never repeat submission',config=feedback_config)))
        code=3
    finally:owner_lease.close()
    if args.command=='run' and accepted_call_id is None:
        ctx=_SUBMISSION_LEDGER_CONTEXT.get()
        if ctx is not None:
            try:row=ctx.ledger.get(ctx.step,ctx.submission_ref,read_only=True)
            except (OSError,ValueError):row=None
            original_id=row.get('call_id') if isinstance(row,dict) else None
            if (isinstance(original_id,str) and row.get('command')=='run'
                    and row.get('original_attempt')==ctx.attempt):
                # A provider can fail after effects and before any accepted
                # receipt. The exact ledger binding still owns that call.
                if result.get('call_id') not in (None,original_id):
                    result=dict(status='integrity_error',call_id=original_id,
                        note='Execution response differs from its exact ledger-bound original call.')
                    code=3
                elif original_integrity_failure:
                    result=dict(result,call_id=original_id)
                elif result.get('status') not in {'known_success','known_failed','authorization_required'}:
                    outcome=bound_call_outcome(feedback_config,original_id)
                    if outcome is None:
                        outcome=dict(status='unknown',call_id=original_id,
                            note='The original call is bound, but its preparation or execution outcome is unconfirmed. Reconcile this same original call if supported; never rerun or resubmit.')
                    result.pop('accepted',None)
                    result.update(outcome)
                    code=2
    if result.get('status')=='integrity_error':code=3
    if (result.get('status') in {'unknown','unresolved','unavailable','integrity_error'}
            and result.get('public_error') is None and isinstance(result.get('note'),str)):
        result=dict(result,public_error=dict(code='execution_evidence_unresolved',diagnostic=result['note']))
    if (result.get('code')!='unsupported_protocol'
            and (args.command in {'run','query','lookup','collect','cancel','reconcile'}
                or args.command in {'compile','research-declare'} and result.get('status')=='caller_error'
                and result.get('accepted') is False)):
        from . import managed_wait
        result['handoff']=managed_wait.handoff(feedback_config,result,args.command,getattr(args,'call_id',None))
    if result.get('code')!='unsupported_protocol' and args.command in {'run','query','collect'}:
        try:
            result=_execution_feedback(result,accepted=accepted,observed=observed,
                command=args.command,operation_started=original_operation_started,work=feedback_work)
        except Exception:
            # Optional navigation cannot erase an original response or change
            # execution/recovery routing. No exception text enters science.
            from . import execution_facts
            result=dict(result,execution_facts=execution_facts.unavailable(
                scope=dict(kind='single_call',node='current')))
    if registered_view is not None and result.get('status')!='integrity_error':
        result=dict(result,**registered_view)
    if (isinstance(result.get('candidate_ids'),list) and current_candidate_refs
            and feedback_config is not None and instance_owner.configuration_root(feedback_config) is not None
            and result.get('status')!='integrity_error'):
        result=dict(result,candidate_ids=[
            current_candidate_refs.get(identity,identity) if isinstance(identity,str) else identity
            for identity in result['candidate_ids']])
    # CLI is a compact model view; the complete collection is already durable.
    if isinstance(result.get('outputs'),list):
        original=result['outputs'];result=dict(result,outputs=[])
        for item in original:
            proposed=dict(result,outputs=[*result['outputs'],item])
            if len(encoded(proposed))>16_000:break
            result['outputs'].append(item)
        if len(result['outputs'])<len(original):result['outputs_omitted_count']=len(original)-len(result['outputs'])
    print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')));return code


def _code_export_entry(root, accepted):
    """Recognize the saved code entry without requiring its temporary export."""
    version=accepted.get('code_version');script=accepted.get('script');prepared=accepted.get('prepared')
    if not isinstance(version,dict) or not isinstance(script,dict) or not isinstance(prepared,dict):return None
    expected=Path(root)/'host-runtime/code-versions/exports'/f'{accepted["scope"]["step"]:03d}'/accepted['call_id']/'tree'/version['entry']
    if (script.get('path')!=str(expected) or prepared.get('local_path')!=str(expected)
            or prepared.get('size_bytes')!=script.get('size_bytes')):return None
    return {key:script.get(key) for key in ('path','size_bytes','file_stat')}


def _compiler_source_version(compiler, reference, subject, *, project=None):
    """Check only the compiler's saved code role and original producer identity."""
    from . import project_layout
    try:version=project_layout.validate_code(project,compiler['code_version'],purpose='compiler')
    except (KeyError,TypeError,ValueError) as error:
        raise IntegrityError('Compiler source code version is malformed') from error
    path=Path(reference['path']);identity=path.parent.name;step=subject['producer_step']
    if (type(step) is not int or step<=0 or re.fullmatch(r'[0-9a-f]{32}',identity) is None
            or path!=Path(f'native-evidence/{step:03d}/compiled-implementations')/identity/'compiler.json'
            or type(compiler.get('version')) is not int or compiler['version']!=1
            or compiler.get('job',{}).get('path')!=f'jobs/{step:03d}.json'
            or 'author' in compiler or 'author_origin' in compiler or compiler.get('author_input') is not None
            or version['selection']!='file'
            or project is None and Path(version['entry']).name!=version['entry']):
        raise IntegrityError('Compiler source code version changed its exact producer binding')
    _validate_base_identity(project,compiler)
    return dict(version)


def _source_control_metadata(config, accepted, *, verify_signatures=False, source=None):
    """Read the accepted source's existing controls without consuming its science."""
    from . import experiment_client,contracts as c,execution_authority as authority,qualification as q,originals,handoff_state
    if accepted.get('execution_authority') is None:return None
    if source is not None and not source.inherited:source=None
    if source is None:
        root=experiment_client.root_for_configuration(config)
    else:
        source=originals.at_step(source,config['scope']['step'])
        root=Path(source.original_root);job=originals.source_job(source)
        records=root/'host-runtime/experiment-control'/f'{job["step"]:03d}'/'records'
        if config.get('record_dir')!=str(records):raise IntegrityError('Scientific control record namespace changed')
    if verify_signatures and not (root/'execution-authority/host-key-source.json').exists():return None
    def entry_owner(path,reference=None):
        owner=originals.source_for_ref(source,reference or {})
        path=Path(path)
        if path.is_absolute():
            if not path.is_relative_to(owner.original_root):
                owner,_=originals.material_owner(owner,dict(source=str(path)))
            path=path.relative_to(owner.original_root)
        relative=originals.relative(path.as_posix())
        key=(originals.identity_key(owner.origin_identity),relative)
        entries=owner._index.get(key,())
        if not entries:
            parts=path.parts;step=None
            if len(parts)>1 and parts[0] in {'jobs','native-evidence'}:
                number=parts[1].split('.')[0]
                if number.isdecimal():step=int(number)
            if step is not None:
                owner=originals.dependency(owner,step)
                entries=owner._index.get((originals.identity_key(owner.origin_identity),relative),())
        if len(entries)!=1 or entries[0].get('visibility') not in {'host_proof','effect_only'}:
            raise IntegrityError('Scientific control lacks an exact transported control entry')
        return owner,relative,entries[0]
    def control_ref(path):
        if source is None:return q._ref(root,path)
        owner,relative,entry=entry_owner(path)
        result=dict(path=relative,size_bytes=entry['size_bytes'])
        if owner.origin_identity!=source.origin_identity:result['origin_identity']=owner.origin_identity
        return result
    def read_control(reference):
        if source is None:return q._read(root,reference)
        if set(reference)-{'origin_identity'} not in ({'path','size_bytes'},{'path','size_bytes','file_stat'}):
            raise IntegrityError('Scientific control original fields changed')
        owner,relative,entry=entry_owner(reference['path'],reference)
        if 'size_bytes' in reference and reference['size_bytes']!=entry['size_bytes']:
            raise IntegrityError('Scientific control differs from its original size')
        actual=originals.resolve_ref(owner,dict(reference,path=relative))
        data=read(actual,32*1024*1024)
        if len(data)!=entry['size_bytes']:raise IntegrityError('Scientific control bytes changed')
        return json.loads(data)
    def control_address(reference):
        if source is None:return q.control_reference(root,reference)['path']
        owner,relative,_=entry_owner(reference['path'],reference)
        return str(Path(owner.original_root)/relative)
    def control(reference):
        if source is not None:return read_control(reference)
        path=Path(reference['path'])
        actual=path if path.is_absolute() else root/path
        if not actual.is_relative_to(root):raise IntegrityError('Scientific control escaped its instance')
        current=proof(actual)
        if (set(reference) not in ({'path','size_bytes'},{'path','size_bytes','file_stat'})
                or any(current[key]!=reference[key] for key in ('size_bytes','file_stat') if key in reference)):
            raise IntegrityError('Scientific control original changed')
        # q owns path/size controls; the execution fingerprint is checked above.
        return q._read(root,dict(path=actual.relative_to(root).as_posix(),size_bytes=reference['size_bytes']))
    material_sources = {}
    def material_job(value, reference):
        owner = None
        if source is not None:
            owner,_,_ = entry_owner(reference['path'],reference)
            owner = originals.at_step(owner,value['step'])
        return handoff_state.material_inputs(root,value,sources=material_sources,source=owner)
    try:
        job=read_control(control_ref(root/'jobs'/f'{config["scope"]["step"]:03d}.json'))
        _validate_base_identity(job.get('project'),accepted)
        attempt=accepted.get('native_attempt') or {};number=attempt.get('number')
        if type(number) is not int or not 0<=number<10000:
            raise IntegrityError('Scientific source has no exact native attempt')
        native=root/'native-evidence'/f'{job["step"]:03d}'
        if number:native=native/'continuations'/f'{number:03d}'
        native_config=(c.read(c.regular(native/'experiment-config.json')) if source is None else
            read_control(control_ref(native/'experiment-config.json')))
        authorization=control(accepted['execution_authority'])
        request_ref=authorization['request'];request=read_control(request_ref)
        request_id=Path(request_ref['path']).parent.name
        if not authority.ID.fullmatch(request_id):raise IntegrityError('Scientific source request identity changed')
        directory=root/'execution-authority/requests'/request_id
        body={key:item for key,item in request.items() if key!='nonce_hash'}
        if (request_ref!=control_ref(directory/'request.json')
                or Path(accepted['execution_authority']['path'])!=directory/'authorization.json'
                or authority.security.request_digest(body)!=request_id):
            raise IntegrityError('Scientific source request original changed')
        allocation_ref=authorization['allocation'];allocation=read_control(allocation_ref)
        decision_ref=authorization['decision'];decision=read_control(decision_ref)
        binding=allocation['binding'];subject=request['subject'];call=accepted['call_id']
        alias=request.get('payload_alias',request['payload']);target=accepted.get('execution_target')
        if (native_config.get('scope')!=accepted['scope'] or native_config.get('native_attempt')!=attempt
                or native_config.get('execution_interface')!=accepted['interface']
                or config.get('scope')!=accepted['scope'] or config.get('native_attempt')!=attempt
                or config.get('execution_interface')!=accepted['interface']
                or accepted['scope'].get('job_ref')!=dict(path=str(root/'jobs'/f'{job["step"]:03d}.json'))
                or job.get('role')!='W' or request['job']!=control_ref(root/'jobs'/f'{job["step"]:03d}.json')
                or allocation_ref!=control_ref(root/'execution-authority/calls'/call/'allocation.json')
                or allocation['call_id']!=call or binding['scope']!=accepted['scope']
                or binding['native_attempt']!=attempt or binding['interface']!=accepted['interface']
                or binding['subject']!=subject or binding['review']!=request['review']
                or binding['payload_alias']!=alias or request['call_id']!=call
                or authorization['scope']!=accepted['scope'] or authorization['native_attempt']!=attempt
                or authorization['interface']!=accepted['interface'] or authorization['call_id']!=call
                or authorization['target']!=target or request['target']!=target
                or authorization['payload_alias']!=alias
                or allocation['native_intent']!=request['native_intent']
                or request['native_intent']!=control_ref(native/'native-intent.json')
                or read_control(request['native_intent'])['task_ref']!=q.control_reference(root,request['job'])
                or decision_ref!=control_ref(directory/'decision.json')
                or decision['request']!=request_ref or decision['nonce_hash']!=request['nonce_hash']
                or not authority.security.decision_authorizes(request['kind'],decision['selected_option'],request['options'])):
            raise IntegrityError('Scientific source differs from its exact accepted authority controls')
        if verify_signatures:
            secret=authority.host_secret(root)
            for signed in (authorization,decision):
                signed_body={key:item for key,item in signed.items() if key!='receipt_hmac'}
                if not authority.hmac.compare_digest(signed.get('receipt_hmac',''),
                        authority.security.receipt_hmac(secret,authority.security.canonical(signed_body))):
                    raise IntegrityError('Scientific source host signature changed')
        seal=read_control(subject['producer_seal']);material=subject['material'];step=subject['producer_step']
        if type(step) is not int or not 0<step<job['step']:
            raise IntegrityError('Scientific source lost its exact accepted producer material')
        if source is None:
            producer = originals.node(root,step)
        else:
            producer,_,_ = entry_owner(subject['producer_seal']['path'],subject['producer_seal'])
            producer = originals.at_step(producer,step)
        material_sources[step] = handoff_state.sealed_facts(root,step,owner=producer,known=dict(seal=seal))
        job = material_job(job,request['job'])
        if (type(step) is not int or not 0<step<job['step']
                or subject['producer_seal']!=control_ref(c.host_record(c.workspace(root,step))/'result-identity.json')
                or not any({key:value for key,value in row.items() if key!='file_stat'}==material
                    for row in seal.get('materials',[]))
                or material not in [*job.get('direct_materials',[]),*[row['material'] for row in job.get('selected_inputs',[])]]
                or alias['path'] not in {request['payload']['path'],material['source'],str(c.workspace(root,job['step'])/material['path'])}
                or alias['size_bytes']!=request['payload']['size_bytes']
                or accepted['script']['size_bytes']!=accepted['prepared']['size_bytes']):
            raise IntegrityError('Scientific source lost its exact accepted producer material')
        control_paths={str(root/'jobs'/f'{job["step"]:03d}.json'),str(native/'experiment-config.json'),
            accepted['execution_authority']['path'],str(directory/'request.json'),
            str(root/'execution-authority/calls'/call/'allocation.json'),str(directory/'decision.json'),
            str(native/'native-intent.json'),control_address(subject['producer_seal'])}
        compiled=[item for item in seal.get('compiled_implementations',[]) if item['material']==material]
        if len(compiled)>1:raise IntegrityError('Scientific source has ambiguous compiler provenance')
        if not compiled:return dict(subject=subject,compiler=None,compiled=None,code_version=None,control_paths=control_paths)
        item=compiled[0];reference=item['compiler'];compiler=read_control(reference)
        if source is not None:
            owner,_,_=entry_owner(reference['path'],reference)
            source=originals.at_step(owner,step);root=Path(source.original_root)
        control_paths.add(control_address(reference))
        version=None
        if 'code_version' in compiler:
            compiler_job=material_job(material_sources[step]['job'],compiler['job'])
            compiler_config=read_control(compiler['configuration'])
            version=_compiler_source_version(compiler,reference,subject,project=compiler_job.get('project'))
            compiler_attempt=compiler_config['native_attempt']['number']
            if type(compiler_attempt) is not int or not 0<=compiler_attempt<10000:
                raise IntegrityError('Scientific compiler native attempt changed')
            compiler_native=root/'native-evidence'/f'{step:03d}'
            if compiler_attempt:compiler_native=compiler_native/'continuations'/f'{compiler_attempt:03d}'
            declarations=[row for row in compiler['implementation'].get('public_capabilities',[])
                if row['key']=='implementation_authoring']
            if (compiler_job.get('step')!=step or compiler_job.get('role')!='W'
                    or compiler['job']!=control_ref(root/'jobs'/f'{step:03d}.json')
                    or compiler['configuration']!=control_ref(root/'host-runtime/experiment-control'/f'{step:03d}'/'interfaces'/f'{compiler_attempt:03d}.json')
                    or compiler['native_intent']!=control_ref(compiler_native/'native-intent.json')
                    or read_control(compiler['native_intent'])['task_ref']!=q.control_reference(root,compiler['job'])
                    or compiler_config['scope'].get('step')!=step
                    or compiler_config['scope'].get('job_ref')!=q.control_reference(root,compiler['job'])
                    or compiler['implementation']!=compiler_config['execution_interface']
                    or len(declarations)!=1 or compiler['contract']!=declarations[0]
                    or any(compiler['capability'].get(key)!=compiler['capability_source'].get(key) for key in ('size_bytes',))
                    or any(request['payload'].get(key)!=item for key,item in compiler['output'].items())):
                raise IntegrityError('Scientific compiler lost its frozen control binding')
            read_control(compiler['capability'])
            control_paths.update(control_address(compiler[key])
                for key in ('job','configuration','native_intent','capability'))
            from . import originals
            seen=set();frozen=[*compiler_job.get('direct_materials',[]),
                *[row['material'] for row in compiler_job.get('selected_inputs',[])]]
            for slot in compiler['inputs']:
                name=slot['semantic_name'];original=slot['original']
                if name in seen:raise IntegrityError('Scientific compiler input slots are ambiguous')
                seen.add(name)
                matches={json.dumps(row,sort_keys=True):row for row in frozen
                    if row['path']==original.get('material_path')}
                if len(matches)!=1:raise IntegrityError('Scientific compiler input has no exact frozen material')
                input_material=next(iter(matches.values()));parts=Path(input_material['path']).parts
                input_step=original.get('producer_step')
                if (type(input_step) is not int or not 0<input_step<step
                        or type(original.get('size_bytes')) is not int
                        or len(parts)<5 or parts[:2]!=('inputs','parents')
                        or parts[2]!=f'{input_step:03d}' or parts[3]!='artifacts'):
                    raise IntegrityError('Scientific compiler input changed its exact producer')
                producer=(originals.node(root,input_step) if source is None else
                    originals.dependency(source,input_step,seal_ref=original['producer_seal']))
                relative=f'native-evidence/{input_step:03d}/result-identity.json'
                producer_seal=(control_ref(Path(producer.original_root)/relative) if source is not None else
                    originals.original_ref(producer,relative) if producer.inherited else
                    q._ref(root,c.host_record(c.workspace(root,input_step))/'result-identity.json'))
                expected=dict(instance_id=producer.origin_identity['goal_id'],producer_step=input_step,
                    producer_seal=producer_seal,material_path=input_material['path'],size_bytes=input_material['size_bytes'])
                producer_facts=material_sources[input_step]
                if producer_facts['owner']!=producer:
                    raise IntegrityError('Scientific compiler input changed its exact producer origin')
                seal=producer_facts['seal']
                if (json.dumps(original,sort_keys=True)!=json.dumps(expected,sort_keys=True)
                        or [{key:value for key,value in row.items() if key!='file_stat'}
                            for row in seal.get('materials',[]) if row['path']==input_material['path']]!=[input_material]
                        or (not producer.inherited and seal.get('job_ref')!=c.record_ref(
                            Path(producer.original_root)/'jobs'/f'{input_step:03d}.json'))
                        or slot['alias']!=input_material['path'] or type(slot['size_bytes']) is not int
                        or slot['size_bytes']!=input_material['size_bytes'] or not isinstance(slot['media_type'],str)):
                    raise IntegrityError('Scientific compiler input alias or original metadata changed')
                control_paths.update((control_address(producer_seal),
                    str(Path(producer.original_root)/relative)))
            output=Path(compiler['output']['path']);client_ref=item.get('client_binding')
            if (type(compiler_config.get('worker_view_version')) is not int or compiler_config['worker_view_version']!=1
                    or compiler_config.get('record_dir')!=str(root/'host-runtime/experiment-control'/f'{step:03d}'/'records')
                    or output.parent.parent!=Path(compiler_config['record_dir']).parent/'implementations'
                    or re.fullmatch(r'I[0-9]{3,}',output.parent.name) is None or output.name!='package.json'
                    or client_ref!=control_ref(output.parent/'client.json')):
                raise IntegrityError('Scientific compiler client lost its sealed control binding')
            client=read_control(client_ref)
            control_paths.add(control_address(client_ref))
            expected=dict(worker_implementation_version=1,implementation_ref=output.parent.name)
            if (set(client)!={'client','public_path','package'} or client['client']!=expected
                    or type(client['client'].get('worker_implementation_version')) is not int
                    or client['package']!=compiler['output']
                    or client['public_path']!=material.get('original_source',material['source'])
                    or not Path(client['public_path']).is_relative_to(c.workspace(root,step)/'artifacts')):
                raise IntegrityError('Scientific compiler client differs from its sealed material')
        return dict(subject=subject,compiler=compiler,compiled=item,code_version=version,control_paths=control_paths)
    except (KeyError,TypeError,AttributeError) as error:
        raise IntegrityError('Scientific source control metadata is malformed') from error


def _validate_base_identity(project, value):
    """Bind frozen metadata without consuming the current base or draft bytes."""
    expected=None if project is None else project['base_identity']
    if (value.get('base_identity')!=expected
            or project is None and 'base_identity' in value):
        raise IntegrityError('Accepted project base identity differs from its original task')


def _code_version_binding(config, accepted, *, source=None):
    return _code_version_facts(config, accepted, source=source)[0]


def _code_version_facts(config, accepted, *, source=None):
    """Check permanent code metadata without opening code, drafts or exports."""
    from . import code_versions, contracts as c, experiment_client, project_layout
    if source is not None and not source.inherited:source=None
    try:version=code_versions._version(accepted['code_version'])
    except (KeyError,TypeError,ValueError) as error:
        raise IntegrityError('Accepted code version binding is malformed') from error
    if config is None or accepted.get('scope')!=config.get('scope'):
        raise IntegrityError('Accepted code version requires its exact task configuration')
    role=config.get('scope',{}).get('role')
    if role!='W' and not (accepted.get('debug_probe') is True and (
            role=='A' and config.get('review_probe_only') is True
            and isinstance(accepted.get('review_probe_candidate'),dict)
            or role in {'A','E'} and config.get('extract_probe_only') is True
            and accepted.get('extract_probe') is True and 'review_probe_candidate' not in accepted)):
        raise IntegrityError('Accepted code version requires its exact task configuration')
    if source is None:
        root,job=experiment_client.configuration_task(config)
    else:
        from . import originals
        source=originals.at_step(source,config['scope']['step'])
        root=Path(source.original_root);job=originals.source_job(source)
        records=root/'host-runtime/experiment-control'/f'{job["step"]:03d}'/'records'
        if (config.get('record_dir')!=str(records) or job.get('role')!=role
                or accepted['scope'].get('job_ref')!=dict(path=str(root/'jobs'/f'{job["step"]:03d}.json'))):
            raise IntegrityError('Accepted code version lost its original task configuration')
        attempt=(accepted.get('native_attempt') or {}).get('number',0)
        if type(attempt) is not int or not 0<=attempt<10000:
            raise IntegrityError('Accepted code version lost its original native attempt')
        native=f'native-evidence/{job["step"]:03d}' + (f'/continuations/{attempt:03d}' if attempt else '')
        frozen=c.read(originals.resolve_ref(source,dict(path=native+'/experiment-config.json')))
        if (frozen.get('scope')!=accepted['scope'] or frozen.get('native_attempt')!=accepted.get('native_attempt')
                or frozen.get('execution_interface')!=config.get('execution_interface')):
            raise IntegrityError('Accepted code version differs from its original native configuration')
    logical=Path(version['logical_root']);entry=Path(version['entry'])
    project=job.get('project')
    try:project_layout.validate_code(project,version,purpose='run')
    except (ValueError,KeyError,TypeError) as error:
        raise IntegrityError('Accepted code version differs from its original project') from error
    _validate_base_identity(project,accepted)
    if version['selection']=='directory':
        valid=((logical==Path('project') if project is not None else logical.parts[0]=='code')
            and experiment_client.supports_frozen_code_directory(config.get('execution_interface',{})))
    else:valid=logical.parts[0]=='code' and len(entry.parts)==1
    if (not valid or accepted.get('debug_probe') is True and version['selection']!='file'
            or accepted.get('source_script')!=str(c.workspace(root,config['scope']['step'])/logical/entry)
            or any(key in accepted for key in ('entry','source_reference','source_input'))):
        raise IntegrityError('Accepted code version differs from its selected logical source')
    return root, job


def verify_scientific_inputs(accepted, *, config=None, context=None):
    """Consume retained code versions and saved data, never current W drafts."""
    items=[*accepted.get('snapshot_files',[])]
    if 'code_version' in accepted:
        from . import code_versions, project_layout
        root,job=_code_version_facts(config,accepted)
        try:
            paths=code_versions.verify(root,step=config['scope']['step'],call_id=accepted['call_id'],
                code_version=accepted['code_version'],context=context)
            project_layout.validate_code(job.get('project'),accepted['code_version'],purpose='run',paths=paths)
        except (OSError,ValueError) as error:
            raise IntegrityError('Accepted code version original changed or is unavailable') from error
    elif (accepted.get('script',{}).get('path')==accepted.get('prepared',{}).get('local_path')
            and 'file_stat' in accepted['script']):
        items=[accepted['script'],*items]
    else:
        # The original non-Git owner consumes its frozen call slots, retaining
        # HEAD's independent-copy identity rather than reopening mutable inputs.
        record=Path(accepted['script']['path']).parent
        items=[accepted['script'],*[dict(path=str(record/'inputs'/item['name']),
            size_bytes=item['size_bytes']) for item in items]]
    for item in items:
        try:current=proof(item['path'],context=context)
        except (OSError,ValueError) as error:
            raise IntegrityError('Accepted scientific input original is unavailable or changed') from error
        if any(current[key]!=item[key] for key in ('size_bytes','file_stat') if key in item):
            raise IntegrityError('Accepted scientific input original changed')
    return accepted


def _observation_file_roles(value, accepted, completed, *, directory=None, source_controls=()):
    """Declared science membership never overrides a same-call control role."""
    observed=value if value is not None else {}
    interface=observed.get('interface',accepted.get('interface',{}))
    fields=('path','size_bytes','file_stat')
    science=[item['source'] for key in ('outputs','scientific_outputs') for item in observed.get(key,[])]
    if observed.get('scientific_source') is not None:science.append(observed['scientific_source']['source'])
    science.extend({key:item.get(key) for key in fields} for item in accepted.get('snapshot_files',[]))
    if isinstance(completed.get('model'),dict):science.append(completed['model'])
    science.extend({key:item.get(key) for key in fields} for item in completed.get('outputs',[]))
    body=interface.get('config_record',accepted.get('config_record',{}))
    record=Path(body.get('record_dir',''))
    if ('code_version' in accepted and record.is_absolute() and len(record.parents)>=4
            and record==record.parents[3]/'host-runtime/experiment-control'/f'{accepted["scope"]["step"]:03d}'/'records'):
        entry=_code_export_entry(record.parents[3],accepted)
        if entry is not None:science.append(entry)
    elif ('code_version' not in accepted and accepted.get('tcad') is None
            and interface.get('terminal_evidence')=='local_process'):
        science.append(accepted['script'])
        if isinstance(accepted.get('source_input'),dict):science.append(accepted['source_input'])
    directory=(Path(directory) if directory is not None else Path(observed['accepted']['path']).parent)
    controls=set(source_controls)|{observed[key]['path'] for key in ('accepted','completed','submission','native_terminal') if key in observed}
    controls.update(str(directory/name) for name in ('accepted.json','completed.json','submission.json'))
    if interface.get('terminal_evidence')=='local_process':
        controls.update(str(directory/name) for name in ('process.json','terminal.json'))
        if 'runs_root' in accepted:controls.update(str(directory/name) for name in ('receipt.json','row.json'))
        science.extend(item for item in completed.get('proofs',[])
            if item.get('path') in {str(directory/'stdout.raw'),str(directory/'stderr.raw')})
    authority=accepted.get('execution_authority')
    if isinstance(authority,dict):controls.add(authority['path'])
    if isinstance(accepted.get('tcad'),dict):
        controls.update(str(directory/name) for name in ('tcad-backend-binding.json','tcad-terminal-binding.json','collected.json'))
        controls.add(accepted['script']['path'])
        for key in ('prepared_ref','authority'):
            item=accepted['tcad'].get(key)
            if isinstance(item,dict) and 'path' in item:controls.add(item['path'])
        for item in observed.get('outputs',[]):
            if item.get('descriptor',{}).get('name')=='tcad_manifest':controls.add(item['source']['path'])
        for item in completed.get('outputs',[]):
            if item.get('name')=='tcad_manifest':controls.add(item.get('path',item.get('local_path')))
    return science,controls


def _cleanup_terminal_code_export(config, call_id, observation):
    """Retire only this call's export after saved terminal and replay cleanup."""
    if (not isinstance(observation,dict) or observation.get('status') not in {'known_success','known_failed'}
            or observation.get('interface',{}).get('terminal_evidence')!='local_process'):
        return
    from . import code_versions, replay_check, storage_policy as storage
    try:
        records=Records(config);directory=records.directory(call_id)
        accepted=records.accepted(call_id)
        if 'code_version' not in accepted:return
        root=_code_version_binding(config,accepted)
        if json.loads(read(directory/'execution-observation.json'))!=observation:return
        verify_observation(observation,lambda item:Path(item['path']),
            interface=config['execution_interface'],verify_files=False)
        if not replay_check.cleanup_confirmed(config,call_id,observation):return
    except Exception:
        return  # An unavailable cleanup proof leaves the exact export intact.
    try:
        code_versions.cleanup_export(root,step=config['scope']['step'],call_id=call_id,
            context=storage.Deadline(65))
    except Exception as error:
        export=root/'host-runtime/code-versions/exports'/f'{config["scope"]["step"]:03d}'/call_id/'tree'
        _diagnostic(RuntimeError(f'Code export cleanup failed for call {call_id} at {export}: '
            f'{type(error).__name__}: {error}'),'Original code export cleanup remains unconfirmed',config=config)


if __name__=='__main__':raise SystemExit(main())
