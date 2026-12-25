"""One fresh native process per scientific role; no model scheduler.

An explicit launcher owns native permissions and functional MCP configuration.
The controller never constructs MCP agent calls. Only explicit qualified continuation
can continue the exact original native thread.
"""
from __future__ import annotations

import json
import hashlib
import errno
from contextlib import ExitStack
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import time

from . import atomic_files, budget_limits, configuration_updates
from . import budget as control_budget, execution, runtime, search, checkpoint, profiles, backends, native_recovery
from .output_repair import OutputRepairRequired
from .experiment_client import child_path as _experiment_child_path, venv_root
from .native_usage import terminal_attempt_tokens, metadata_stop, transport_diagnostic, read_observation, MetadataUnavailable
from . import prompts
from .guidance import role_contract, purpose, is_builtin_worker_instruction, REQUEST_CONVENTIONS
from .contracts import (ACTIONS, actions, ROLE_INSTRUCTIONS, record_ref, file_ref, host_record, read,
                        seal_result, workspace, write, NATIVE_TASK_INSTRUCTION, decode_scientific_output,
                        native_outcome, MissingScientificReportError, json_bytes)


RESUME_INSTRUCTION = prompts.load('runtime_protocol', 'resume_instruction')
OUTPUT_REPAIR_INSTRUCTION = prompts.load('runtime_protocol', 'output_repair_instruction') + ' '
WORK_REPAIR_INSTRUCTION = prompts.load('runtime_protocol', 'work_repair_instruction') + ' '
FRAGMENT_INSTRUCTION = prompts.load('runtime_protocol', 'fragment_instruction')
WORKER_EXPLORATION_STEP = prompts.load('role_w', 'exploration_step')
NEW_CONTEXT_INSTRUCTION = prompts.load('runtime_protocol', 'new_context_instruction')
CODEX_TURN_SCOPE = prompts.load('runtime_protocol', 'codex_turn_scope')
AUTHOR_INSTRUCTION = prompts.load('runtime_protocol', 'author_instruction')
OPERATOR_INTERRUPT_VERSION = 1
MAX_INLINE_GOAL_BYTES = 24 * 1024


def _direct_task_brief(job, task):
    """Use only the loaded task's assigned objective and public facts."""
    from . import contracts as c
    if job.get('formal_review'):return None
    objective=task.get('global',{}).get('objective')
    materials=job.get('global_materials') or []
    goal=job.get('goal_text')
    if (not isinstance(goal,str) or not materials or not isinstance(materials[0],dict)
            or objective!=materials[0].get('path')):
        return None  # Sparse or historical frozen tasks keep their original entry.
    rules=c.response_instructions(job)
    brief={key:value for key,value in task.items()
        if key not in {*rules,'public_root','implementation_reuse','delivery_selection','lineage','execution_facts','research_notes','research_note_recording',
            'experiment_execution','managed_execution_wait'}}
    lineage=task.get('lineage')
    if isinstance(lineage,dict):
        lineage=dict(lineage)
        preview=lineage.get('research_preview')
        if isinstance(preview,dict):
            preview=c._short_research_preview(preview)
            if isinstance(preview.get('source'),dict) and preview.get('memory_source')==preview['source']:
                preview.pop('memory_source')
            lineage['research_preview']=preview
        brief['lineage']=c._compact_model_view(lineage)
    facts=task.get('execution_facts')
    if facts:
        brief['execution_facts']=facts
    notes=task.get('research_notes')
    if notes:
        if isinstance(notes,dict) and isinstance(facts,dict):
            # These two summaries can point at the same exact history index.
            # Keep the navigation and its scope together with execution facts.
            notes=dict(notes)
            navigation=notes.get('navigation')
            scope=notes.get('scope')
            if navigation and scope and navigation==facts.get('navigation') and scope==facts.get('scope'):
                for key in ('navigation','scope','source_cutoff','node_count'):
                    if notes.get(key) is not None and notes.get(key)==facts.get(key):
                        notes.pop(key)
        brief['research_notes']=notes
    if isinstance(brief.get('lineage'),dict):
        # First-turn navigation is already linked in the structured fields.
        # Keep every assigned source in the frozen task and all evidence in reach.
        brief.pop('reading_order',None)
        lineage=brief['lineage']
        nominations=(lineage.get('candidates') or {}).get('nominations')
        if isinstance(nominations,dict) and nominations.get('source_step') is None and nominations.get('preview_in_index'):
            nominations.pop('scope',None)
        preview=lineage.get('research_preview') or {}
        source=preview.get('source') or {}
        for parent in brief.get('parents') or []:
            if not isinstance(parent,dict) or type(source.get('source_step')) is not int:continue
            if parent.get('conclusion')!=f"inputs/parents/{source['source_step']:03d}/conclusion.json":continue
            if parent.get('summary') and preview.get('scientific_summary')==parent['summary']:
                preview.pop('scientific_summary')
            if parent.get('limitations') and preview.get('limitations_in')==parent['conclusion']:
                preview.pop('limitations_in')
    # The objective text was frozen by the task producer, never read here from
    # a guessed path. Oversized originals remain whole at the assigned locator.
    if len(goal.encode('utf-8'))<=MAX_INLINE_GOAL_BYTES:
        brief['objective_text']=goal
        remaining=MAX_INLINE_GOAL_BYTES-len(goal.encode('utf-8'))
        assigned={row['path'] for row in materials[1:] if isinstance(row,dict) and isinstance(row.get('path'),str)}
        updates=task.get('global',{}).get('updates') or []
        frozen=[];used=0
        for row in job.get('global_update_texts') or []:
            if (not isinstance(row,dict) or row.get('path') not in assigned
                    or row.get('path') not in updates or not isinstance(row.get('text'),str)):continue
            entry=dict(path=row['path'],text=row['text'])
            size=len(json.dumps(entry,ensure_ascii=False).encode('utf-8'))+2
            if size>min(4096-used,remaining):continue
            frozen.append(entry);used+=size;remaining-=size
        if frozen:brief['global_update_texts']=frozen
    else:
        brief['objective_original']=dict(path=objective,size_bytes=len(goal.encode('utf-8')),
            instruction='Read this complete assigned objective before work; all requirements apply.')
    return c._whitelist_task_view(job,brief,select_keys=False)


class _NativeProgress:
    """Bounded diagnostic of accepted lifecycle frames, never an idle policy.

    Times are relative to this invocation's monotonic sample, not restartable
    deadlines. Tool intervals describe observed matching starts and ends only;
    missing frames cannot prove that a tool or model was idle. Identities stay
    in memory solely to match active tool items and never enter the summary.
    """
    def __init__(self, started_at):
        self.started_at = started_at
        self.first = self.last = None
        self.events = self.tool_starts = self.tool_completions = 0
        self.tools = set()
        self.wait_started = None
        self.wait_seconds = 0.
        self.limited = False

    def limit(self, now):
        """End an uncertain interval without inventing tool completions."""
        self.limited = True
        if self.wait_started is not None:
            self.wait_seconds += max(0., now - self.wait_started)
        self.wait_started = None
        self.tools.clear()

    def observe(self, progress, now):
        if (not isinstance(progress, dict)
                or set(progress) - {'phase', 'state', 'thread_id', 'turn_id', 'item_id'}
                or not isinstance(progress.get('phase'), str)
                or progress['phase'] not in {'model', 'tool', 'compaction', 'retry'}
                or not isinstance(progress.get('state'), str)
                or progress['state'] not in {'started', 'progress', 'completed'}):
            return
        identifiers = [progress.get('thread_id')]
        identifiers.extend(progress[key] for key in ('turn_id', 'item_id') if key in progress)
        if any(not isinstance(value, str) or not 1 <= len(value) <= 256
                or any(ord(char) < 32 or ord(char) == 127 for char in value) for value in identifiers):
            return
        phase, state = progress['phase'], progress['state']
        if phase == 'tool':
            if 'item_id' not in progress: return
            key = (progress['thread_id'], progress.get('turn_id'), progress['item_id'])
            if state == 'started':
                if key in self.tools: return
                if len(self.tools) >= 256:
                    self.limit(now)
                    return
                if not self.tools: self.wait_started = now
                self.tools.add(key)
                self.tool_starts += 1
            elif key not in self.tools:
                return
            elif state == 'completed':
                self.tools.remove(key)
                self.tool_completions += 1
                if not self.tools:
                    self.wait_seconds += max(0., now - self.wait_started)
                    self.wait_started = None
        elif phase == 'model' and self.tools:
            # Model traffic does not prove which overlapping tools finished.
            # Stop the unclosed interval and report the lost coverage instead.
            self.limit(now)
        sample = dict(seconds=round(max(0., now - self.started_at), 6), phase=phase, state=state)
        if self.first is None: self.first = sample
        self.last = sample
        self.events += 1

    def snapshot(self, now):
        waiting = self.wait_seconds
        if self.wait_started is not None: waiting += max(0., now - self.wait_started)
        return dict(version=1, coverage='partial' if self.events else 'unknown',
            clock='monotonic_since_native_start', observed_seconds=round(max(0., now - self.started_at), 6),
            events=self.events, first=self.first, last=self.last, tracking_limited=self.limited,
            tools=dict(started=self.tool_starts, completed=self.tool_completions, open=len(self.tools),
                observed_wait_seconds=round(waiting, 6) if self.tool_starts else None))


def _needs_new_context_brief(intent):
    return (intent.get('context_mode') == 'new_context'
        and intent.get('continuation_kind') in {'repair', 'reentry', 'operator_resume', 'automatic_recovery', 'execution_wake'})


def write_science_resume(work, *, intent):
    """Publish the public brief frozen by fragment admission, without reads."""
    details=None
    try:
        value,details=checkpoint.resume_parts(intent.get('science_resume'))
        available=True
    except (TypeError, ValueError):
        available = False
    if not available:
        value = dict(task='science-task.json', diagnostic='science_resume_view_unavailable',
            scope='Original task, permissions and same-call reconciliation remain binding; no execution grant.')
    if details is not None:
        from . import atomic_files
        path=Path(work)/value['details']['path']
        atomic_files.replace_bytes(path,checkpoint._bytes(details),mode=0o400)
    write(Path(work) / 'work/science-resume.json', value)


def write_repair_source_projection(root, step, work, intent, *, settings=None, prior_records=None):
    """Publish exact public draft bytes or the frozen missing-evidence diagnostic."""
    from . import continuation, contracts as _contracts
    spec = intent.get('repair_source_projection')
    if (spec is None or intent.get('context_mode') != 'new_context'
            or (intent.get('output_repair') is None and intent.get('work_repair') is None)):
        raise continuation.ResumeUnavailable('worker_resume_repair_source_unavailable')
    if spec.get('status')=='source_unavailable':
        expected,raw_bytes=continuation._missing_repair_source_projection(
            (intent.get('work_repair') or intent['output_repair'])['source_attempt'])
    else:
        attempt = intent['attempt']
        records = (execution.records(root, step) if prior_records is None else list(prior_records))[:attempt]
        if len(records) != attempt or attempt < 1:
            raise continuation.ResumeUnavailable('worker_resume_repair_source_unavailable')
        expected, raw_bytes = continuation._acquire_repair_source_projection(
            root, step, records, intent, settings=settings)
    if expected is None or spec != expected or raw_bytes is None:
        raise continuation.ResumeUnavailable('worker_resume_repair_source_unavailable')
    target = Path(work) / 'work' / 'repair-source-output.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError('Repair source projection target cannot be a symlink')
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.tmp')
    tmp.write_bytes(raw_bytes)
    tmp.chmod(0o400)
    os.replace(tmp, target)
    return target


def interrupt_binding(record, step, attempt, intent):
    """Pure binding to this accepted original; never select another attempt."""
    return dict(version=1, reason='operator_interrupt', step=step, attempt=attempt,
        task_ref=intent['task_ref'], native_intent_ref=dict(path=str(record / 'native-intent.json')))


def _interrupt_requested(record, binding):
    """The native owner observes only its exact durable interrupt request."""
    from .contracts import regular
    path = record / 'interrupt.request'
    if not path.exists() and not path.is_symlink():
        return False
    if read(regular(path)) != binding:
        raise ValueError('Native interrupt request changed its exact original binding')
    return True


class _OperatorInterrupt(RuntimeError):
    pass


def _thread_instruction(base):
    """The Codex developer text: one fixed prefix per role thread, never per turn."""
    return base+'\n'+CODEX_TURN_SCOPE+'\n'+REQUEST_CONVENTIONS


AUTHOR_THREAD_INSTRUCTION = _thread_instruction(AUTHOR_INSTRUCTION)


def _unresolved_call_view(job, task, *, queryable, terminal=()):
    """Compact unresolved rows already frozen in the task; no record reads."""
    from scidiscovery.operations.execution import PENDING_EXECUTION_STATES
    facts=task.get('execution_facts')
    if not isinstance(facts,dict):return None
    current={'current',f'{job["role"]}{job["step"]:03d}'}
    # Verified results delivered by this owner supersede the frozen task's
    # older status. Do not turn a terminal wake into another polling request.
    rows=[];superseded=0
    for row in facts.get('calls') or []:
        if not isinstance(row,dict) or row.get('status') not in {*PENDING_EXECUTION_STATES,'unknown'}:continue
        if row.get('node') in current and row.get('call_id') in terminal:
            superseded+=1;continue
        entry={key:row[key] for key in ('call_id','node','status','submission_ref','blocking_submission_ref') if key in row}
        navigation=row.get('navigation')
        if isinstance(navigation,dict) and navigation.get('reconcile'):entry['reconcile']=navigation['reconcile']
        # Only this task's own tool can query its own original call.
        entry['query']=('exp' if queryable and row.get('node') in current
            and isinstance(row.get('call_id'),str) and row['call_id'] else 'original_entry')
        rows.append(entry)
    total=facts.get('unresolved_calls')
    if not rows and total==superseded and not facts.get('unresolved_omitted'):return None
    if not rows and 'unresolved_calls' not in facts:return None
    view=dict(calls=rows)
    for key in ('scope','navigation','source_cutoff','unresolved_calls','unresolved_omitted','unresolved_id_access'):
        if key in facts:view[key]=facts[key]
    if superseded:
        view['counts_scope']='Frozen task snapshot; supplied verified terminal results supersede its unresolved counts.'
    return view


def _same_thread_updates(job, requester_job, delivered_guidance, *, reuse_prior=True):
    """Compare frozen updates and delivery facts without replaying the objective."""
    def identities(rows):
        return {(row['guidance_id'], row['revision']): row for row in rows}
    received=identities(delivered_guidance or [])
    previous=identities([*requester_job.get('user_guidance',[]),*(delivered_guidance or [])])
    current=identities(job.get('user_guidance',[]))
    if job['step']==requester_job['step']:
        # A live next-turn input stays effective for the remainder of its own
        # task, even though that task was frozen before the input arrived.
        current.update(identities(delivered_guidance or []))
    added=[];inline_remaining=8192
    for index,row in enumerate(job.get('user_guidance',[])):
        identity=(row['guidance_id'],row['revision'])
        if identity in received or reuse_prior and identity in previous:continue
        entry={key:row[key] for key in ('guidance_id','revision','kind','scope','target','effective_step')}
        size=len(row['text'].encode('utf-8'))
        if size<=min(4096,inline_remaining):entry['text']=row['text'];inline_remaining-=size
        else:entry.update(original=dict(path='science-task.json',pointer=f'/user_guidance/statements/{index}/text'),
            text_omitted=True,size_bytes=len(row['text'].encode('utf-8')))
        added.append(entry)
    positions={(row['guidance_id'],row['revision']):index
        for index,row in enumerate(requester_job.get('user_guidance',[]))}
    expired=[]
    for identity,revision in previous:
        if (identity,revision) in current:continue
        row=previous[identity,revision]
        entry=dict(guidance_id=identity,revision=revision)
        if row.get('input_id'):entry['input_id']=row['input_id']
        else:
            entry['previous_statement']=dict(node=f'W{requester_job["step"]:03d}',
                path='science-task.json',pointer=f'/user_guidance/statements/{positions[identity,revision]}')
            preview=row['text'].encode('utf-8')[:min(512,inline_remaining)].decode('utf-8',errors='ignore')
            if preview:entry['text_preview']=preview;inline_remaining-=len(preview.encode('utf-8'))
            if preview!=row['text']:entry.update(text_omitted=True,size_bytes=len(row['text'].encode('utf-8')))
        expired.append(entry)
    update={}
    if added or expired:
        update['user_guidance']=dict(statements=added,expired=expired,
            instruction='Retain unchanged user statements; the listed expired statements no longer apply. User statements grant no execution permission or scientific qualification.')
    if (not reuse_prior and job.get('global_materials')
            or job.get('global_materials',[])!=requester_job.get('global_materials',[])):
        update['global_materials']=[dict(path=row['path']) for row in job.get('global_materials',[])]
    previous_updates={row['path']:row for row in requester_job.get('global_update_texts',[])}
    changed=[]
    for row in job.get('global_update_texts',[]):
        if reuse_prior and previous_updates.get(row['path'])==row:continue
        entry=dict(path=row['path'])
        size=len(row['text'].encode('utf-8'))
        if size<=min(4096,inline_remaining):entry['text']=row['text'];inline_remaining-=size
        else:entry.update(text_omitted=True,size_bytes=len(row['text'].encode('utf-8')))
        changed.append(entry)
    if changed:update['global_update_texts']=changed
    # A same-thread fallback may need current constraints and original paths,
    # but the immutable objective is already in that native context. Effective
    # goal changes arrive as identified user guidance or frozen update texts.
    return update


def _probe_workspace_allowed(permissions):
    workspace = permissions.get('effective', {}).get('workspace')
    if workspace == 'host' and permissions.get('enforcement', {}).get('workspace') == 'mac_pi_host':
        # Host access is not permission to add tools to a declared read-only task.
        return permissions['requested']['workspace'] == 'workspace-write'
    return workspace in {'workspace-write', 'danger-full-access'}


def _review_probe_intent(job, intent, *, author=False, final_return=False):
    """Only an ordinary frozen final delivery review may receive this surface."""
    from . import delivery_review
    return (job.get('role')=='A' and job.get('experiment_mode')=='local'
        and job.get('project') is None and not author and not final_return
        and not any(job.get(key) for key in ('formal_review','purpose','final_only','final_report',
            'engineering_repair','author_correction','correction_request'))
        and intent.get('output_repair') is None and intent.get('work_repair') is None
        and delivery_review.scope(job)=='delivery_review')


def _extract_probe_intent(job, intent, *, author=False, final_return=False):
    from .experiments import _extract_probe_eligible
    return (job.get('experiment_mode')=='local' and not author and not final_return
        and intent.get('output_repair') is None and intent.get('work_repair') is None
        and _extract_probe_eligible({},job,intent))


def _execution_request_binding(job, intent, interface, command, launcher, tool, *, author=False,
        final_return=False, allow_early_receipt=False):
    """The exact execution instructions this invocation can actually deliver."""
    if interface is None or author or intent.get('output_repair') is not None:return None
    from . import budget_notice, delivery_review, experiments
    local_executor=interface.get('executor')=='local_execution:command'
    if interface.get('extract_probe_only') is True:
        if local_executor or not _extract_probe_intent(job,intent,author=author,final_return=final_return):return None
        binding=dict(command=command,lifecycle=dict(query=interface['capabilities'].get('query') is True),
            result_protocol=interface['result_protocol'],extract_probe=dict(
                default_timeout_seconds=experiments.PROBE_DEFAULT_TIMEOUT_SECONDS,access='read-only',outputs='stdout/stderr only'))
        if launcher is not None:binding['launcher']='work/.task-bin/exp'
        if tool is not None:binding['blocking_tool']={key:value for key,value in tool.items() if key!='shell_tool'}
        return binding
    if interface.get('reviewer_probe_only') is True:
        if local_executor or not _review_probe_intent(job,intent,author=author,final_return=final_return):return None
        binding=dict(command=command,lifecycle=dict(query=interface['capabilities'].get('query') is True),
            result_protocol=interface['result_protocol'],review_probe=dict(max_calls=delivery_review.MAX_PROBE_CALLS,
                default_timeout_seconds=experiments.REVIEW_PROBE_DEFAULT_TIMEOUT_SECONDS,
                candidate='../candidate',candidate_access='read-only',outputs='stdout/stderr only'))
        if launcher is not None:binding['launcher']='work/.task-bin/exp'
        if tool is not None:binding['blocking_tool']={key:value for key,value in tool.items() if key!='shell_tool'}
        return binding
    binding=dict(command=command,lifecycle=interface['capabilities'],result_protocol=interface['result_protocol'])
    if allow_early_receipt:
        binding['allow_early_receipt'] = True
    empty_correction=(delivery_review.scope(job)=='delivery_correction'
        and not ((job.get('search') or {}).get('breadth') or {}).get('mechanisms'))
    if delivery_review.scope(job)=='delivery_correction':
        binding['frozen_mechanisms']=[dict(number=row['ordinal'],mechanism_ref=row['mechanism_ref'])
            for row in ((job.get('search') or {}).get('breadth') or {}).get('mechanisms',[])]
    if job.get('role')=='W':
        from scidiscovery.operations.execution import LOCAL_RESULT_PROTOCOL
        from . import experiment_client, worker_research
        ordinary_research_worker=(budget_notice.ordinary_worker(job,intent,author=author,final_return=final_return)
            and worker_research.applicable(job)
            and not job.get('author_correction') and not job.get('correction_request'))
        if 'worker_run_max_seconds' in interface and not empty_correction:
            binding['run_timeout']=dict(max_seconds=interface['worker_run_max_seconds'])
            if 'worker_run_default_timeout_seconds' in interface:
                binding['run_timeout']['default_timeout_seconds']=interface['worker_run_default_timeout_seconds']
        capabilities=() if local_executor else interface.get('public_capabilities',[])
        container=next((row.get('public_summary',{}) for row in capabilities
            if (row.get('key'),row.get('schema_id')) in {('task_container','scidiscovery.task-container.v1'),
                ('docker_container','scidiscovery.docker-container.v1')}
            and row.get('kind')=='execution' and row.get('payload_schema_version')==1
            and row.get('media_type')=='application/json' and isinstance(row.get('public_summary'),dict)),{})
        facts=[]
        if container.get('cwd')=='per_call_scratch_outside_app':
            facts.append('Each call runs in its own scratch directory outside /app.')
        elif container.get('cwd')=='per_call_scratch':
            facts.append('Each call runs in its own container scratch directory.')
        if (container.get('code')=='complete_host_frozen_code_directory' and job.get('project') is None
                and experiment_client.supports_frozen_code_directory(interface)):
            facts.append('The complete frozen code/ directory is available.')
            if job.get('native_subagents') is True and launcher is not None and ordinary_research_worker:
                facts.append('Subagents may submit scoped subtree runs directly from the task root.')
        optional=container.get('optional_result')
        if (isinstance(optional,dict) and optional.get('path')=='artifacts/result.json'
                and optional.get('protocol')==interface['result_protocol']==LOCAL_RESULT_PROTOCOL):
            facts.append('Candidates must be explicitly registered to qualify for delivery '
                '(listing outputs alone does not register a candidate). Write observed measurements to artifacts/result.json. '
                'Keep whole files out of stdout and print only short relevant excerpts.')
        if facts:binding['task_container']=' '.join(facts)
        if local_executor and interface.get('result_protocol')==LOCAL_RESULT_PROTOCOL:
            binding['result_declarations']=('Non-project Local calls require an independent experiments/<name> directory '
                'separate from code/. Delivery candidates must be explicitly registered. '
                'Write observed measurements to artifacts/result.json. See exp help run and exp help register.')
    if tool is not None:binding['blocking_tool']=tool
    if launcher is not None:
        from .shared_input_views import EXPERIMENT_BIN
        binding['launcher']=(EXPERIMENT_BIN/'exp').as_posix()
    return binding


def _delivered_execution_binding_unchanged(job, requester, outcome, session, digest):
    """A matching configuration alone is no proof of a delivered tool menu."""
    return (outcome.get('native_started') is True
        and (outcome.get('native_activity_observed') is True or outcome.get('terminal_observed') is True)
        and (outcome.get('technical_diagnostic') or {}).get('original_call_state')!='not_submitted'
        and outcome.get('request_execution_binding_sha256')==digest
        and outcome.get('thread_id')==session['thread_id']
        and all(requester.get(key)==job.get(key) for key in
            ('configuration_revision','experiment_mode','native_subagents',
             'managed_execution_wait','native_role_instruction')))


def _response_request_binding(job, intent, *, author=False, final_return=False):
    """Full ordinary-W response contract, independent of execution registration."""
    from . import budget_notice, contracts as c, delivery_review
    if (not budget_notice.ordinary_worker(job,intent,author=author,final_return=final_return)
            or intent.get('output_repair') is not None or intent.get('work_repair') is not None):
        return None
    return dict(version=1,role=job['role'],scope=delivery_review.scope(job),
        rules=c.response_instructions(job),schema=c.result_schema(job['role'],
            job.get('handoff_protocol',c.HANDOFF_PROTOCOL),'selection' in job,**c.response_options(job)))


def _delivered_response_rules(requester, outcome, session, *, intent):
    """Only this ordinary turn's observed delivery can attest its full contract."""
    from . import turn_input
    binding=_response_request_binding(requester,intent)
    return (binding is not None
        and outcome.get('native_started') is True
        and (outcome.get('native_activity_observed') is True or outcome.get('terminal_observed') is True)
        and (outcome.get('technical_diagnostic') or {}).get('original_call_state')!='not_submitted'
        and outcome.get('thread_id')==session['thread_id']
        and outcome.get('request_response_binding_sha256')==turn_input.digest(binding))


def _identified_guidance_view(job, view):
    """Enrich this prompt only; historical frozen task projections stay exact."""
    if not isinstance(view,dict) or not isinstance(view.get('statements'),list):return view
    frozen=job.get('user_guidance',[])
    rows=view['statements']
    if len(rows)!=len(frozen):return view
    identified=[]
    for public,original in zip(rows,frozen):
        if not isinstance(public,dict) or any(public.get(key)!=original.get(key) for key in
                ('text','kind','target','effective_step','scope')):return view
        identity={key:original[key] for key in ('guidance_id','revision') if key in original}
        identified.append(dict(public,**identity))
    return dict(view,statements=identified)


def _delivery_return_advice(job, advice):
    """Attach repair advice to the rendered request, never to its frozen original."""
    if not isinstance(advice,dict):return advice
    # Only a validated final-review return projects next_action and its exact
    # decision_request onto W's consultation-advice row.
    if (job.get('role')!='W' or advice.get('relation')!='consultation_advice'
            or advice.get('next_action')!='resume_research'):
        return advice
    from .guidance import DELIVERY_RETURN_REPAIR, WORKER_DELIVERY_OWNER_RETURN_REPAIR
    return dict(advice,repair_guidance=(WORKER_DELIVERY_OWNER_RETURN_REPAIR
        if job.get('worker_delivery_owner') is True else DELIVERY_RETURN_REPAIR))


def _empty_delivery_catalogue_view(job, task):
    """Explain an explicit frozen zero, never a missing or abbreviated preview."""
    from . import delivery_review
    if (job.get('role')!='A' or purpose(job)!='delivery_review'
            or delivery_review.scope(job)!='delivery_review'
            or delivery_review.rework_reason(job) is not None):
        return None
    declared=job.get('configured_delivery')
    if not isinstance(declared,dict) or declared.get('configured') is not True:return None
    selection=job.get('selection')
    if (not isinstance(selection,dict) or selection.get('version')!=2
            or selection.get('normal_step')!=job.get('step')):
        return None
    candidates=((job.get('history') or {}).get('view') or {}).get('candidates')
    if not isinstance(candidates,dict) or candidates.get('coverage')=='unavailable':return None
    # The frozen public-history count describes registered observations, even
    # with partial scientific coverage. Empty preview rows alone prove nothing.
    count=(selection['candidate_count'] if 'candidate_count' in selection
        else candidates['candidate_count'] if 'candidate_count' in candidates
        else candidates.get('count'))
    comparison=task.get('delivery_comparison')
    if (type(count) is not int or count!=0
            or isinstance(comparison,dict) and comparison.get('rows')):
        return None
    # Unknown or contradictory explicit counts cannot establish an empty catalogue.
    for evidence,fields in ((selection,('candidate_count',)),(candidates,('candidate_count','count'))):
        if any(key in evidence and (type(evidence[key]) is not int or evidence[key]!=count) for key in fields):
            return None
    from .guidance import EMPTY_DELIVERY_CATALOGUE
    return dict(registered_candidate_count=0,declared_delivery=dict(declared),guidance=EMPTY_DELIVERY_CATALOGUE)


def _worker_rework_notice(state):
    used=state['resume_research_used']
    limit=state['max_resume_research']
    bound='' if state['lineage_known'] else 'at least '
    count=f'Final A resume_research count is {bound}{used} (limit {limit}). '
    if used>=limit:
        return count+'0 left. After `decision`, final A can deliver or finish only, with no return to W even for correction.'
    return count+f'At most {limit-used} more full research returns, subject to time and final A judgment.'


def render_scientific_request(job, task, intent, *, backend_name, instruction_transport,
        budget_status=None, remaining=None, execution_interface=None, managed_command=None,
        author=None, final_return=False, wake_results=None, resume_session_accepted=None,
        managed_launcher=None, managed_tool=None, retained_instruction=None,
        requester_job=None, delivered_guidance=None, execution_binding_unchanged=False,
        requester_facts_delivered=None, response_rules_delivered=False, response_delivery=None,
        allow_early_receipt=False):
    """Pure rendering of the complete request; no later response-format appends.

    Static conventions and rules fixed for the whole native thread go to the
    instruction channel once; the user turn carries only task facts and changes.
    """
    if response_delivery is not None:response_delivery.clear()
    from . import budget_notice, continuation as worker_continuation, contracts as c, delivery_review
    ordinary_w=budget_notice.ordinary_worker(job,intent,author=bool(author),final_return=final_return)
    formal=bool(job.get('formal_review'))
    output_repair=intent.get('output_repair') is not None
    repairs=bool(intent.get('output_repair') or intent.get('work_repair'))
    review_probe=(execution_interface is not None and execution_interface.get('executor')!='local_execution:command'
        and execution_interface.get('reviewer_probe_only') is True
        and _review_probe_intent(job,intent,author=bool(author),final_return=final_return))
    extract_probe=(execution_interface is not None and execution_interface.get('executor')!='local_execution:command'
        and execution_interface.get('extract_probe_only') is True
        and _extract_probe_intent(job,intent,author=bool(author),final_return=final_return))
    if (execution_interface is not None and (
            execution_interface.get('reviewer_probe_only') is True and not review_probe
            or execution_interface.get('extract_probe_only') is True and not extract_probe)):
        execution_interface=None;managed_command=None;managed_launcher=None;managed_tool=None
    continuation=bool(intent.get('worker_continuation'))
    same_context=(intent.get('context_mode')!='new_context' and
        (resume_session_accepted if resume_session_accepted is not None else
            intent.get('context_mode') in {'same_context','same_session'}
            or isinstance(intent.get('session'),dict)))
    prior=(requester_job if same_context and not author and job.get('role')=='W'
        and isinstance(requester_job,dict) and requester_job.get('role')=='W' else None)
    previous_rules=c.response_instructions(prior) if prior is not None else None
    def schema_for_job(value):
        return c.result_schema(value['role'],value.get('handoff_protocol',c.HANDOFF_PROTOCOL),
            'selection' in value,**c.response_options(value))
    same_schema=(prior is not None and delivery_review.scope(prior)==delivery_review.scope(job)
        and schema_for_job(prior)==schema_for_job(job)
        and ordinary_w and not repairs and response_rules_delivered)
    first_delivery_correction=worker_continuation.is_first_delivery_correction(
        job,same_context=same_context,continuation_active=continuation)
    brief=None if author or same_context else _direct_task_brief(job,task)
    execution_prefix='';prefix_end=None
    if brief is not None and not repairs and not final_return and isinstance(brief.get('parents'),list):
        brief=dict(brief,parents=[_delivery_return_advice(job,row) for row in brief['parents']])
    schema=c.result_schema(job['role'],job.get('handoff_protocol',c.HANDOFF_PROTOCOL),
        'selection' in job,**c.response_options(job,author_closeout=bool(author)))
    from .guidance import role_instruction
    instruction=job['native_role_instruction'] if 'native_role_instruction' in job else role_instruction(job)
    codex_thread=backend_name=='codex' and instruction_transport=='developer'
    author_base=False
    if author:
        if 'stage_intent' in schema['properties']:
            schema['properties']['stage_intent']['enum']=['decision']
        if not (codex_thread and same_context):instruction=AUTHOR_INSTRUCTION;author_base=True
    if formal:
        instruction=task['review_instruction']
        contract=job['role_purpose_instruction'] if 'role_purpose_instruction' in job else role_contract(job)
        if task.get('role_contract')!=contract:instruction+='\n'+contract
        if codex_thread:instruction+='\n'+CODEX_TURN_SCOPE
        prompt=('Read science-task.json and exact reviewed inputs. Assess evidence independently before requester explanations. '
            'Do not edit the subject. Return one JSON object with the four final_response verdict/findings fields. '
            'A pass grants no execution permission; reading is not blinded or isolated.')
    else:
        rules={} if author else c.response_instructions(job)
        additions={};replacements={}
        if brief is not None:
            # The brief excludes response rules; deliver their current version
            # once in the instruction layer, including frozen-task append rules.
            replacements=rules
            additions={}
        elif same_context and not author and backend_name=='pi' and instruction_transport=='prompt':
            # Pi puts rules in user messages that compaction can evict during resume.
            replacements=dict(rules);additions={}
        elif prior is not None:
            # Compare independent static rules; ID navigation and the mechanism
            # namespace may change without repeating the role's standing menu.
            replacements=({key:value for key,value in rules.items() if previous_rules.get(key)!=value}
                if same_schema else dict(rules))
            additions={}
        elif same_context and job['role']=='W' and not author:
            # Sparse/historical callers without the delivered predecessor must
            # supply every current constraint, including a scope transition.
            replacements=dict(rules);additions={}
        else:
            for key,value in rules.items():
                if task.get(key)==value:continue
                if isinstance(value,str) and isinstance(task.get(key),str) and value.startswith(task[key]):
                    additions[key]=value[len(task[key]):].strip()
                else:replacements[key]=value

        def rule_text(replacements,additions):
            text=('Current response rules; scope binds: '+json.dumps(replacements,ensure_ascii=False,separators=(',',':'))
                if replacements else '')
            if additions:
                text+='\nAppend task rules:\n'+'\n'.join(key+': '+value for key,value in additions.items())
            return text
        full_rules_rendered=not additions and replacements==rules
        menu=backends.renderer(backend_name).response_guidance(schema)
        retained=bool(codex_thread and same_context and not continuation
            and author and retained_instruction==AUTHOR_THREAD_INSTRUCTION)
        # Rules fixed for this whole thread go to the developer text: all rules
        # of a non-W task (its thread never changes task), and only the
        # role-wide memory rule of W, whose thread may change node or scope.
        thread_rules=codex_thread and not retained and not author
        moved=thread_rules and job['role']!='W'
        # W_STANDING_RULES is identical for every W task, so a thread that
        # changes node or scope keeps one developer prefix.
        w_standing=job['role']=='W' and not author_base and not retained
        if w_standing:
            def strip(value):
                return value.replace(c.RESEARCH_MEMORY_RULE+'\n','') if isinstance(value,str) else value
            replacements={key:strip(value) for key,value in replacements.items()}
            additions={key:strip(value) for key,value in additions.items() if strip(value)}
        if moved:replacements={};additions={}
        format_rule=rule_text(replacements,additions)
        menu_rendered=not codex_thread or moved
        if codex_thread:
            if retained:instruction=retained_instruction
            else:
                instruction=_thread_instruction(instruction)
                if w_standing:instruction+='\n'+c.W_STANDING_RULES
                if moved:
                    instruction+=('\nResponse rules for this task; scope binds: '
                        +json.dumps(rules,ensure_ascii=False,separators=(',',':'))+menu)
            # Ordinary resumed turns with unchanged rules stay compact; repair
            # turns need the complete current field menu even in that thread.
            if not moved and (retained or author or repairs or not same_context
                    or (not same_schema and (format_rule or continuation))):
                format_rule+=menu
                menu_rendered=True
        else:
            instruction+=('\n'+REQUEST_CONVENTIONS+('\n'+c.W_STANDING_RULES if w_standing else '')
                +('\n'+format_rule if format_rule else '')+menu)
        # A full receipt is minted only for text rendered on this turn, or a
        # delta whose unchanged rules and schema have independent delivery proof.
        # Narrow repair/author turns never carry ordinary response delivery on.
        if response_delivery is not None and (same_schema or full_rules_rendered and menu_rendered):
            binding=_response_request_binding(job,intent,author=bool(author),final_return=final_return)
            if binding is not None:
                from . import turn_input
                response_delivery['request_response_binding_sha256']=turn_input.digest(binding)
        prompt=('Use the author-closeout facts below.' if author else
            'Continue from the existing task and the updates below.' if same_context else
            'Work from the task below and its linked originals.'
            if brief is not None else 'Read science-task.json and the inputs it names.')
        if brief is not None:
            objective_text=brief.pop('objective_text',None)
            if objective_text is not None:
                prompt+='\nOriginal objective ('+brief['global']['objective']+'):\n'+objective_text+'\n'
            # Execution help is selected below; fresh turns keep its stable
            # prose ahead of response rules and changing task/binding facts.
            prefix_end=len(prompt)
        if codex_thread and format_rule:prompt+=format_rule if format_rule.startswith('\n') else '\n'+format_rule
        if final_return:
            prompt+=(' This is the protected final return: conclude now, without starting a new role, audit or experiment. '
                'Reaching the reference token, time or step ceilings does not cancel this return, but the original call limits, '
                'permissions and delivery qualification still apply.')
        elif (job['role'] in {'A','H','W'} and not author and not repairs
                and purpose(job) not in {'closeout','worker_consultation','delivery_review','delivery_correction'}
                and not job.get('final_report') and not job.get('final_only')):
            if job['role']=='H':
                prompt+=' Follow-up targets are advice; they grant nothing and do not require a handoff.'
            elif job['role']=='A':
                prompt+=(' Complete the judgment you were asked for and follow role_contract. Advisory targets do not end the research. '
                    'If the shared token or time balance is zero or below, keep the originals and gaps as they are; '
                    'the final-return admission and permissions still hold.')
    if brief is not None:
        if 'user_guidance' in brief:
            brief['user_guidance']=_identified_guidance_view(job,brief['user_guidance'])
        prompt+='\nTask: '+json.dumps(brief,ensure_ascii=False,separators=(',',':'))
        if (intent.get('context_mode')=='new_context' and
                (_needs_new_context_brief(intent) or intent.get('continuation_kind')=='fragment' or continuation)):
            prompt+='\nFull frozen task in science-task.json.'
    if not author and not repairs and not final_return:
        catalogue=_empty_delivery_catalogue_view(job,task)
        if catalogue is not None:
            prompt+='\nDelivery catalogue: '+json.dumps(catalogue,ensure_ascii=False,separators=(',',':'))
    if budget_status:
        prompt+='\n'+json.dumps(budget_status,ensure_ascii=False,separators=(',',':'))
    ordinary_research=ordinary_w and not any(job.get(key) for key in
        ('engineering_repair','author_correction','correction_request'))
    if ordinary_research and (state:=job.get('delivery_review_state')) is not None:
        prompt+='\n'+_worker_rework_notice(state)
    if same_context and job['role']=='W' and not author:
        calibrated=(execution_binding_unchanged if requester_facts_delivered is None else requester_facts_delivered)
        updates=_same_thread_updates(job,prior or dict(step=None),delivered_guidance if prior is not None else [],
            reuse_prior=prior is not None and calibrated)
        if updates:prompt+='\nTask updates: '+json.dumps(updates,ensure_ascii=False,separators=(',',':'))
    if execution_interface is not None and not author and not output_repair:
        from . import experiment_client
        bounded_client=managed_launcher is not None or experiment_client.supports_same_turn_wait(execution_interface)
        scope=delivery_review.scope(job)
        empty_correction=(scope=='delivery_correction'
            and not ((job.get('search') or {}).get('breadth') or {}).get('mechanisms'))
        combined_shell=(job['role']=='W' and managed_launcher is not None and not final_return
            and not job.get('final_only') and not job.get('final_report') and not empty_correction)
        direct_shell=combined_shell and (managed_tool or {}).get('shell_tool')=='shell'
        exp_available=managed_tool is not None or managed_launcher is not None or managed_command==['exp']
        bridge_available=managed_tool is not None or managed_launcher is not None
        queryable=exp_available and execution_interface['capabilities'].get('query') is True
        binding_introduced=((not same_context or continuation or prior is not None and not execution_binding_unchanged)
                and not (prior is not None and execution_binding_unchanged
                    and delivery_review.scope(prior)==scope))
        if binding_introduced:
            # A fresh context, or a resumed thread now bound to another node.
            tool_binding=_execution_request_binding(job,intent,execution_interface,managed_command,
                managed_launcher,managed_tool,final_return=final_return,allow_early_receipt=allow_early_receipt)
            prompt+='\nExecution: '+json.dumps(tool_binding,ensure_ascii=False,separators=(',',':'))
        execution_help=''
        if review_probe and binding_introduced:
            execution_help+=' '+prompts.load('runtime_protocol','review_probe_help')
        if extract_probe and binding_introduced:
            execution_help+=' '+prompts.load('runtime_protocol','extract_probe_help')
        if direct_shell and (not same_context or not execution_binding_unchanged):
            execution_help+=(' For shell commands containing exp run, pass the whole command directly to '
                'scid_experiment.shell. It waits for shell exit and returns the output.')
        if exp_available and not same_context and not (review_probe or extract_probe or empty_correction):
            if managed_tool is not None and not combined_shell:
                execution_help+=' Use scid_experiment.exp for managed commands. See exp help.'
            elif managed_launcher is not None:
                execution_help+=' `exp` is on PATH (paths are relative to the task root). Run `exp help` or `exp help <command>` for CLI syntax.'
        if brief is not None:execution_prefix+=execution_help
        else:prompt+=execution_help
        if job['role']=='W':
            from . import worker_research
            if scope=='delivery_correction' and (not same_context or first_delivery_correction):
                if empty_correction:
                    prompt+=' Use retained evidence only; this correction has no frozen mechanism for new execution.'
                else:
                    prompt+=' Use only the frozen mechanism numbers (see exp help run).'
            elif not same_context and worker_research.applicable(job):
                search=job.get('search') or {}
                sources=worker_research.initial_sources(dict(breadth=search.get('breadth'),
                    worker_research_seed=(search.get('worker_research') or {}).get('seed',[])))
                refs=[];active_count=0
                for ref,(_,_,status) in sources.items():
                    if status!='active':continue
                    active_count+=1
                    if len(refs)<4 and isinstance(ref,str) and worker_research.public_text(ref,128)==ref:refs.append(ref)
                if refs:
                    prompt+=(' Frozen mechanism choices: '
                        +json.dumps(dict(refs=refs,omitted_count=active_count-len(refs)),ensure_ascii=False,separators=(',',':'))
                        +'. Reuse an active ref or declare a new mechanism (see exp help run and exp help research-declare).')
                else:
                    prompt+=' Reuse an active mechanism or declare a new one (see exp help run and exp help research-declare).'
            if bounded_client and not same_context:
                execution_help=''
                if combined_shell:
                    execution_help+=(' Batch known edits and exp submission in one non-login shell call. '
                        'Submit only after the edits succeed. Use the assigned mechanism and wait options. '
                        'Check the terminal receipt or retained output against the criterion and return the call ID and observed result.')
                    if allow_early_receipt:
                        execution_help+=' For an early receipt, follow its handoff and review the original call when it finishes.'
                    if not direct_shell:
                        if backend_name=='codex':execution_help+=' Set login:false.'
                        if managed_tool is not None:execution_help+=' If the shell yields, wait on the same session.'
                else:
                    execution_help+=' Batch known local preparation in one shell call.'
                if not bridge_available:
                    # The task-bound bridge's help and receipts supply these
                    # details. Other clients may not carry that guidance.
                    execution_help+=(' Keep the original call identity while waiting and collecting its terminal result. '
                        'Read output_preview first, then output_dir as needed.')
                if backend_name=='codex' and managed_tool is None:
                    execution_help+=(' For Codex shell fallback use exec_command with yield_time_ms:30000 '
                        '(the supported outer maximum). In a compatible JavaScript tool wrapper, await the command '
                        'and at most five write_stdin resumes with yield_time_ms:30000 in that same outer call, '
                        'using only its returned original session_id while it remains running. Set the wrapper\'s '
                        'own supported wait long enough; if it yields, resume its original cell. Never repeat exp run '
                        'to recover a pending response.')
                if brief is not None:execution_prefix+=execution_help
                else:prompt+=execution_help
        wake_rows=(wake_results or {}).get('executions',[]) if intent.get('execution_wake') else []
        terminal={row['call_id'] for row in wake_rows if isinstance(row,dict)
            and isinstance(row.get('call_id'),str) and row['call_id']
            and row.get('status') in {'known_success','known_failed'}}
        unresolved=_unresolved_call_view(job,task,queryable=queryable,terminal=terminal)
        rows=unresolved['calls'] if unresolved is not None else []
        if unresolved is not None:
            if same_context or brief is None:
                prompt+='\nUnresolved calls: '+json.dumps(unresolved,ensure_ascii=False,separators=(',',':'))
            original_entries=[row for row in rows if row['query']=='original_entry']
            if original_entries:
                historical=any(row.get('node') not in {None,'current',f'{job["role"]}{job["step"]:03d}'} for row in original_entries)
                prompt+=(' Reconcile historical calls at their assigned original entries.' if historical else
                    ' Reconcile these calls at their assigned original entries.')
            if rows or unresolved.get('unresolved_omitted'):
                prompt+=' Never resubmit an unresolved call.'
    if (job['role']=='W' and not author and not output_repair
            and ('managed_execution_wait' in job or execution_interface is not None or intent.get('execution_wake'))
            and not (execution_interface is not None and (managed_tool is not None or managed_launcher is not None))
            and (not same_context or continuation or intent.get('execution_wake')
                or prior is not None and not execution_binding_unchanged)
            and not (prior is not None and execution_binding_unchanged and same_schema)):
        execution_help=(' In an execution result, handoff.action finalize_response means return your final JSON now, and '
            'return_control means end this turn so the host can wait for the pending call and wake you.')
        if brief is not None:execution_prefix+=execution_help
        else:prompt+=execution_help
    recovery=(intent.get('continuation_kind')=='operator_resume'
        or intent.get('continuation_kind')=='reentry' and intent.get('explicit_recovery'))
    if (intent.get('automatic_recovery') or {}).get('reason')=='native_report_missing':
        prompt+=(' The previous turn did not provide the required scientific report. '
            'Inspect retained work, candidates and completed results; finish only the remaining work '
            'under the current task and permissions, then submit the required scientific JSON object.')
    if remaining is not None:
        prompt+='\n'+json.dumps(remaining,separators=(',',':'))
        if not repairs and not recovery:
            prompt+='\n'+RESUME_INSTRUCTION
    if repairs:
        request=intent.get('work_repair') or intent['output_repair']
        prompt+='\n'+(WORK_REPAIR_INSTRUCTION if intent.get('work_repair') else OUTPUT_REPAIR_INSTRUCTION)
        prompt+=json.dumps({key:request[key] for key in ('code','diagnostic')},ensure_ascii=False,separators=(',',':'))
    if intent.get('execution_wake'):
        if wake_results is None:
            prompt+=' Read work/execution-results.json and continue your original work; never rerun an accepted call.'
        else:
            prompt+=(' Continue your original work from the execution data below. Use work/execution-results.json '
                'when you need full results or more calls. Never rerun an accepted call.\n'
                +json.dumps(wake_results,ensure_ascii=False,separators=(',',':'))+'\n')
    if continuation:
        continuity=intent['worker_continuation']
        prompt+=(' This continues the same W session; judge the advice within the current task and permissions.'
            if continuity['mode']=='resume_requested' else
            ' This is a new context; judge the advice in the current task.')
        advice_step=continuity.get('advice_step')
        if type(advice_step) is int and 0<advice_step<job['step']:
            path=f'inputs/parents/{advice_step:03d}/conclusion.json'
            advice_parent=next((parent for parent in task.get('parents',[])
                if parent.get('conclusion')==path),None)
            advice=(advice_parent if advice_parent is not None
                and advice_parent.get('relation')=='consultation_advice'
                and any(isinstance(advice_parent.get(key),str) and advice_parent[key].strip()
                    for key in ('scientific_result','summary')) else None)
            if (same_context and not repairs and not author and not final_return
                    and advice_parent is not None and advice_parent.get('role')=='E'):
                prompt+=(' Verify key decision-relevant numbers, units, scope and boundary items against exact source originals, '
                    'and check recall for omissions after any lossy or single-pass scan (such as OCR); keep missing evidence explicit.')
            if advice is None:
                prompt+=f' Read the new advice in {path}.'
            elif same_context or brief is None:
                # The new task already binds this public view. Append it to
                # the resumed user turn; a fresh turn gets it in Task above.
                public={key:value for key,value in advice.items() if key!='history_alias'}
                if not repairs and not author and not final_return:
                    public=_delivery_return_advice(job,public)
                prompt+='\nConsultation advice: '+json.dumps(c._compact_model_view(public),
                    ensure_ascii=False,separators=(',',':'))+'\n'
        # Codex retains the original developer prefix across consultation returns.
        if (ordinary_research and codex_thread and same_context
                and is_builtin_worker_instruction(job.get('native_role_instruction'))):
            prompt+='\n'+WORKER_EXPLORATION_STEP
        # Repair instructions already prohibit rerun/resubmit or unknown-call
        # replay; ordinary continuation states it once unless resumed above.
        if not repairs and remaining is None:
            prompt+=' Do not rerun a call whose outcome is unknown.'
    try:
        resumed_brief,_=checkpoint.resume_parts(intent.get('science_resume'))
        has_resumed_brief=True
    except (TypeError,ValueError):
        has_resumed_brief=False
    if has_resumed_brief and (intent.get('continuation_kind')=='fragment' or _needs_new_context_brief(intent)):
        prompt+='\nFrozen resume brief: '+json.dumps(resumed_brief,ensure_ascii=False,separators=(',',':'))
    elif intent.get('continuation_kind')=='fragment':prompt+='\n'+FRAGMENT_INSTRUCTION
    if intent.get('continuation_kind')=='operator_resume':
        prompt+=(' Operator explicitly continued this same interrupted task. Preserve prior work, consumed budgets and context history. '
            'First inspect retained original experiment calls and query/reconcile unknown calls through their original handles; '
            'never replay an accepted or unknown experiment. This new model turn grants no new experiment permission. '
            'Native context mode: '+intent['context_mode']+'.')
    if intent.get('continuation_kind')=='reentry' and intent.get('explicit_recovery'):
        prompt+=(' '+('Automatic' if intent.get('automatic_recovery') else 'Explicit')+' recovery of this same interrupted task; keep partial files, evidence, consumed budgets and context history. '
            'Inspect original experiment handles first. Query/reconcile uncertain originals; never replay an accepted or unknown experiment. '
            'Missing billing/authorship stays incomplete and grants no extra qualification or permission. Native context mode: '
            +intent['context_mode']+'.')
    if _needs_new_context_brief(intent) and not has_resumed_brief:
        prompt+=' '+NEW_CONTEXT_INSTRUCTION
    if intent.get('context_mode')=='new_context' and intent.get('repair_source_projection') is not None:
        if intent['repair_source_projection'].get('status')=='source_unavailable':
            prompt+=(' Read work/repair-source-output.json: the original repair draft is unavailable. '
                'Keep this missing evidence explicit and continue only the accepted repair from available task evidence; '
                'do not invent prior output or replay original experiment calls.')
        else:
            prompt+=' Read work/repair-source-output.json: unverified original response bytes from this task to repair.'
    if author:
        prompt+=(' Author-only closeout: read '+author['facts']+'. Completed originals only; '
            'no experiment/training/refinement/submission/replay/backend query/collection. '
            'Original calls are read-only; stage_intent=decision; no consultation, handoff or continued work. '
            'Assess original goals, evidence and limitations; write only needed artifacts/. ')
        prompt+=json.dumps(author['limits'],separators=(',',':'))
    if prefix_end is not None and execution_prefix:
        prompt=prompt[:prefix_end]+'\n'+execution_prefix.lstrip()+prompt[prefix_end:]
    prompt=backends.renderer(backend_name).compose_instructions(prompt,instruction,instruction_transport)
    return prompt,instruction,schema



def usage(root: Path, *, budget_events=None):
    """Sum distinct node meters, never re-add cumulative observations."""
    from . import accepted_budget
    return accepted_budget.usage(root, head=budget_events.state if budget_events is not None else None)

def _complete_reported_tokens(root,step):
    """Strict advisory sample: missing endpoint/coverage never contributes zero."""
    from . import contracts as c
    total=0;accepted=0
    for record in execution.records(root,step):
        if not (record/'native-intent.json').exists():continue
        accepted+=1
        intent=c.read(c.regular(record/'native-intent.json'))
        if intent.get('task_ref')!=c.record_ref(c.regular(Path(root)/'jobs'/f'{step:03d}.json')):
            raise ValueError('Advisory sample task identity changed')
        if not (record/'native-outcome.json').exists():return None,'current_usage_inflight'
        outcome=c.native_outcome(record)
        if type(outcome.get('returncode')) is not int:return None,'terminal_endpoint_unavailable'
        if not (record/'usage.json').exists():return None,'meter_unavailable'
        value=c.read(c.regular(record/'usage.json'))
        if _usage_event(dict(type='turn.completed',usage=value))!=value:return None,'meter_unavailable'
        metadata=outcome.get('metering')
        if metadata is None:
            try:metadata=read_observation(record/'usage-observation.json')
            except MetadataUnavailable:return None,'terminal_coverage_unavailable'
        if not isinstance(metadata,dict) or metadata.get('coverage')!='terminal':return None,'terminal_coverage_unavailable'
        if metadata.get('subagent_usage_coverage') == 'unknown':return None,'subagent_usage_unreported'
        # Present native session counters explicitly leave delay unmeasured.
        # Do not upgrade that lower bound to a complete sample for a number.
        if metadata.get('reporting_delay_unmeasured') is not False or metadata.get('inflight_usage_unknown') is not False:
            return None,'reporting_delay_unmeasured'
        total+=value['input_tokens']+value['output_tokens']
    return (total,None) if accepted else (None,'accepted_attempts_unavailable')


def cycle_token_advice(root,state,*,usage_snapshot=None,budget_snapshot=None):
    """Reported-token reference only, independent of admission and shared clocks."""
    from . import accepted_budget
    head = accepted_budget.read(root)
    advice = head['search']['portfolio']['token_advice']
    samples = [dict(w_step=row['w_step'], a_steps=[row['a_step']],
        science_refs=[dict(source_step=step,pointer='/scientific_result') for step in (row['w_step'],row['a_step'])],
        reported_tokens=row['reported_tokens']) for row in advice['samples']]
    reasons = []
    if advice['complete_sample_count'] < 2:reasons.append('insufficient_complete_local_cycles')
    current=usage(root) if usage_snapshot is None else usage_snapshot
    limits=control_budget.snapshot(root) if budget_snapshot is None else budget_snapshot
    if current.get('blocking_unknown_count', bool(current.get('unknown_steps'))) or current.get('reserved_unknown_steps'):
        reasons.append('usage_unknown')
    spent=current.get('accounted_tokens',current.get('observed_tokens'));ceiling=limits.get('max_tokens')
    remaining=max(0,ceiling-spent) if type(ceiling) is int and type(spent) is int and spent>=0 else None
    if 'max_tokens' not in limits or not (ceiling is None or type(ceiling) is int) or type(spent) is not int or spent<0:
        reasons.append('current_balance_unavailable')
    mean=advice['reported_tokens_sum']/advice['complete_sample_count'] if advice['complete_sample_count'] else None
    if mean is not None and mean<=0:reasons.append('nonpositive_sample_mean')
    reasons=list(dict.fromkeys(reasons));available=not reasons
    return dict(accounted_tokens=spent,max_tokens=ceiling,accepted_attempt_count=head['dispatch_count'],status='available' if available else 'unavailable',reference_cycles=remaining/mean if available and remaining is not None else None,
        minimum_samples=2,complete_sample_count=advice['complete_sample_count'],excluded_sample_count=advice['excluded_sample_count'],reasons=reasons,
        mean_reported_tokens=mean,remaining_reported_tokens=remaining,samples=samples,excluded_samples=[],
        scope='Reported native W/A tokens in complete child-local cycles only; inherited costs, H/E/audit/external calls and shared time are excluded from sample averages. Remaining balance includes current local usage. Not an execution grant or guarantee; existing time, steps and FINAL limits apply.')

def _usage_event(event):
    if event.get('type') != 'turn.completed':
        return None
    value = event.get('usage')
    if not isinstance(value, dict) or any(type(value.get(k)) is not int or value[k] < 0
                                          for k in ('input_tokens', 'output_tokens')):
        return None
    cached = value.get('cached_input_tokens', 0)
    if type(cached) is not int or not 0 <= cached <= value['input_tokens']:
        return None
    return dict(input_tokens=value['input_tokens'], cached_input_tokens=cached, output_tokens=value['output_tokens'])


def _load_published_native_task(root, step, *, material_sources):
    from . import accepted_budget, handoff_state
    from . import contracts as _contracts
    from .protocol import require_current, require_job_format, require_settings_format

    base = require_current(root)
    head = accepted_budget.load(root, base=base)
    frozen = _contracts.read_accepted_task(root, step, head=head)
    retained = require_job_format(frozen['job'])
    job, review = handoff_state.material_input_facts(root, retained, sources=material_sources, base=base)
    policy = configuration_updates.policy_for_job(root, job, base=base, head=head)
    _contracts.require_task_view_version(job)
    inputs = dict(base=base, head=head, policy=policy)
    if review is not None:
        inputs['review_binding'] = review
    return job, require_settings_format(policy), frozen['science_task'], inputs


def execute_native(root: Path, step: int, *, final_report=None):
    """Submit once, then wait for the same durable local runner."""
    job, settings, _, _ = _load_published_native_task(root, step, material_sources={})
    record = execution.record(root, step)
    record.mkdir(parents=True, exist_ok=True)
    job_path = root / "jobs" / f"{step:03d}.json"
    profile_binding = profiles.binding(settings, job)
    role_settings = backends.role_settings(settings, job=job)
    initial_backend=backends.selected(role_settings).for_job(job)
    initial_backend.project_skills(root,role_settings,job)
    initial_backend.validate_profile(profile_binding.get('native_profile') or profiles.selected(settings,job['role']))
    node_anchor = control_budget.accept_node(root, job, final_report=final_report)
    if not control_budget.task_step_available(root, step) and not (node_anchor or {}).get('final_return'):
        raise control_budget.NodeBudgetUnavailable('step_limit')
    if node_anchor is not None and job['role'] == 'W' and search.launch_reason(root, job):
        raise ValueError('W dispatch violates its frozen search authorization')
    anchor = search.accept(root, job) if node_anchor is None else None
    intent = dict(step=step, task_ref=record_ref(job_path), prepared_at=time.time(),
        operator_interrupt_version=OPERATOR_INTERRUPT_VERSION, **profile_binding,
        **(dict(search_slice=anchor) if anchor is not None else {}),
        **(dict(budget_slice=node_anchor) if node_anchor is not None else {}))
    if job.get('worker_continuation') is not None:
        from . import continuation
        intent.update(continuation.consultation_launch(root,job,settings=role_settings,
            backend=initial_backend,profile=profile_binding['native_profile']))
    from . import accepted_budget
    accepted_budget.accept_native(root,step,record,intent)
    runtime.start(root, step)
    return wait_native(root, step)


def wait_native(root: Path, step: int, *, _reentry_started=False, inventory=None):
    """Completion polling is transport; only the original outcome can seal."""
    record = execution.record(root, step)
    startup_until = time.monotonic() + 5
    reentry_started = _reentry_started
    while True:
        from . import managed_wait
        if (record/managed_wait.NAME).exists() and not (execution.origin(root,step)/'result-identity.json').exists():
            managed_wait.wait_and_wake(root,step)
            record=execution.record(root,step);startup_until=time.monotonic()+5
            inventory=None
            continue
        state = runtime.node_state(root, step)
        if state == 'unstarted' and read(record / 'native-intent.json').get('continuation_kind') in {'reentry','automatic_recovery'} and not reentry_started:
            runtime.start(root, step, read(record / 'native-intent.json')['attempt'])
            reentry_started = True
            startup_until = time.monotonic() + 5
            continue
        if state == 'interrupted':
            from . import continuation
            continuation.reenter(root, step)
            record = execution.record(root, step)
            inventory=None
            reentry_started = True
            startup_until = time.monotonic() + 5
            continue
        if state in {"terminal", "sealed"}:
            from . import continuation, worker_delivery
            job = read(root / 'jobs' / f'{step:03d}.json')
            fragments = checkpoint.enabled(root, job)
            if state == 'terminal':
                # Outcome publication precedes the runner's final writes. Wait
                # for this exact owner before sealing or returning control.
                runner = record / 'runner-process.json'
                if runner.exists() and runtime.process_live(read(runner), execution.identity(root, step)):
                    time.sleep(.1)
                    continue
                refused = control_budget.prelaunch_budget_reason(root, step, record)
                from . import contracts as c
                if inventory is None:inventory=c.accept_current_inventory(root,step)
                elif inventory.root!=root or c.job_record(inventory.job)!=job or inventory.record!=record:
                    raise ValueError('Current inventory belongs to another task or attempt')
                if refused is not None:
                    raise control_budget.NodeBudgetUnavailable(refused)
                if control_budget.cleaned_wall_stop(inventory.policy, job, inventory.native_outcome):
                    raise control_budget.NodeBudgetUnavailable('wall_limit')
                decision = continuation.automatic_decision(root, step,inventory=inventory)
                if decision['action'] in {'continue','retry'}:
                    raise continuation.AutomaticRecoveryRequired(decision,inventory=inventory)
                if (decision['action']=='stop'
                    and decision.get('reason') in {'automatic_recovery_attempt_limit','automatic_recovery_retry_limit',
                        'automatic_recovery_continue_limit','automatic_recovery_wait_limit'}
                    and job.get('purpose')=='worker_consultation' and job.get('role') in {'H','A','E'}
                    and native_recovery.completed_report_missing(inventory.native_outcome)):
                    raise c.IncompleteNativeTurnError('Optional consultation exhausted recovery without a scientific report',
                        inventory=inventory,record=record,outcome=inventory.native_outcome)
            try:result = continuation.seal_or_repair(root, step,inventory=inventory)
            except managed_wait.ExecutionWaiting:
                continue
            if result.get('fragment_continuation') is True:
                record = execution.record(root, step)
                inventory=None
                startup_until = time.monotonic() + 5
                continue
            return result
        if state != "running":
            if state in {'unknown','unstarted'} and time.monotonic() < startup_until:
                # A probe can race original receipt publication. Re-probe only
                # this accepted execution in the existing startup window; a
                # second file read cannot turn the earlier unknown into proof
                # of a bad identity. Waiting never permits another submission.
                time.sleep(.05)
                continue
            # The exact owner can publish while node_state checks receipts.
            # Collect that same outcome through the normal terminal checks;
            # this late publication never authorizes another launch.
            if (record / 'native-outcome.json').exists():
                continue
            raise RuntimeError("Original native execution is unknown; preserved without replay")
        time.sleep(.1)


def _shared_view_context(root, job, intent, limits, *, final_return=None, author_permit=None,
        author_start_seconds=None):
    """Finite mechanical preparation, bounded only by existing hard clocks.

    Shared balance and ordinary node targets are soft for accepted work; they
    must not become a fresh readonly preparation deadline.
    """
    from . import shared_input_views, storage_policy
    seconds=shared_input_views.ALIAS_SECONDS+10
    if final_return is not None:
        policy=control_budget.node_limits(root,job)
        seconds=min(seconds,policy['max_seconds']-control_budget._node_duration(root,job,intent,limits))
        if limits.get('final_wall_seconds_remaining') is not None:
            seconds=min(seconds,limits['final_wall_seconds_remaining'])
    if author_permit is not None:
        start_seconds=(intent['budget_slice']['previous_seconds']
            if author_start_seconds is None else author_start_seconds)
        elapsed=control_budget._node_duration(root,job,intent,limits)-start_seconds
        seconds=min(seconds,author_permit['max_seconds']-elapsed)
    if seconds<=0:raise TimeoutError('Original native hard deadline reached before readonly preparation')
    return storage_policy.Deadline(seconds)


def _cleanup_code_exports(root, exports, *, launch_started, process, cleanup, bridge_stopped, work=None):
    """Only this runner's selected exports, after every actual reader stopped."""
    if not bridge_stopped or (launch_started and (process is None or cleanup != 'observed_group_cleaned')):
        return
    if exports and work is not None and sys.platform == 'darwin':
        from . import mac_input_view
        # Publication can fail before the backend returns a release callback.
        # A retry must find the same export inodes as the staged links.
        if mac_input_view.registered(root, work):
            return
    from . import code_versions, experiments as e, shared_input_views
    for export_step, call_id in dict.fromkeys(exports):
        try:
            if call_id == shared_input_views.HISTORY_CODE_CALL_ID:
                code_versions.cleanup_history_repo(root, view_step=export_step)
            else:
                code_versions.cleanup_export(root, step=export_step, call_id=call_id)
        except (OSError, ValueError) as error:
            e._diagnostic(error, 'Native context code export cleanup failed', config=None)


def _budget_notice_launch(backend, args, work, attempt, env, view_facts, context, *, diagnostic=None):
    """Compatibility entry point; provider owns notice qualification and launch."""
    return backend.prepare_launch(args,work,attempt,env,view_facts,context,diagnostic=diagnostic)


def _stopped_process_failure(*, native_started, process_id, returncode, terminal_observed,
        native_failure, error, stop, terminal_fault, cleanup, technical_diagnostic):
    """Project a stopped producer's mechanical exit without native completion.

    Identity and cleanup observations belong to the caller. This pure consumer
    neither acquires originals nor interprets provider prose or acceptance.
    """
    if (native_started is True and process_id is not None and type(returncode) is int
            and terminal_observed is False and native_failure is None
            and error is None and stop is None and terminal_fault is None
            and technical_diagnostic is None and cleanup == 'observed_group_cleaned'):
        return native_recovery.classify(dict(type='turn.incomplete' if returncode == 0 else 'error',
            code='native_process_exit'))
    return None


def _presubmission_rpc_rejection(*, process_started, launch_failed, thread_reported, native_thread_event,
        native_activity_observed, native_failures, native_failure, technical_diagnostic):
    """Positive stage 1/2 app-server refusal before any thread was reported.

    The caller supplies only facts this invocation observed. An inherited
    accepted thread ID is not a report from this transport; an actually
    reported thread, launch qualification failure or any activity is not this.
    """
    from .native_usage import transport_diagnostic
    diagnostic=transport_diagnostic(technical_diagnostic)
    rejections=[item for item in native_failures if isinstance(item,dict)
        and 'native_rpc_rejected' in (item.get('codes') or ())]
    return bool(process_started and not launch_failed and not thread_reported
        and native_thread_event is None and native_activity_observed is False
        and diagnostic is not None and diagnostic['original_call_state']=='not_submitted'
        and diagnostic['thread_bound'] is False and diagnostic['turn_bound'] is False
        and rejections and len(rejections)==len(native_failures)
        and isinstance(native_failure,dict)
        and 'native_rpc_rejected' in (native_failure.get('codes') or ())
        and native_failure.get('submission_stage') in (1,2)
        and native_failure.get('not_accepted') is True
        and all(item.get('submission_stage')==native_failure['submission_stage']
            and item.get('not_accepted') is True for item in rejections))


def _resume_session_preflight(root, job, record, intent, settings, validate, *, direct=False):
    """Seal only a vanished optional session before opening the submit window.

    Continuation validation wraps session errors, but can also fail while reading
    immutable originals. Only its specifically wrapped missing-session failure
    supplies this proof; binding corruption and other host I/O still reject.
    """
    from .continuation import ResumeUnavailable
    try:
        return validate()
    except (FileNotFoundError, ResumeUnavailable) as error:
        missing_session = (isinstance(error, FileNotFoundError) if direct else
            isinstance(error, ResumeUnavailable)
                and str(error) == 'worker_resume_metadata_unavailable'
                and isinstance(error.__cause__, FileNotFoundError))
        if not missing_session:
            raise
        runtime._prelaunch_outcome(root,job,record,intent,
            reason='native_resume_session_unavailable',error=error,settings=settings,
            diagnostic_code='resume_identity_unavailable')
        raise


def _latest_started_thread_launch(root, step, attempt, session, *, prior_record, prior_outcome):
    """Acquire one exact preceding launch; uncertainty blocks older metadata."""
    for number in range(attempt-1,-1,-1):
        source=prior_record if number==attempt-1 else execution.record(root,step,number)
        outcome=(prior_outcome if source==prior_record else
            native_outcome(source) if (source/'native-outcome.json').exists() else None)
        if outcome is None or type(outcome.get('native_started')) is not bool:
            break
        if outcome.get('native_started') is False:
            continue
        thread=outcome.get('thread_id')
        if isinstance(thread,str) and thread and thread!=session['thread_id']:
            continue
        if thread!=session['thread_id']:
            break
        return number,source,outcome
    return None


def _output_repair_tool(job, session, tool, outcome, *, legacy_argv=None):
    """Keep only the managed tool that this exact retained thread received."""
    role=job.get('role')
    thread=(session or {}).get('thread_id')
    if (not isinstance(thread,str) or not thread or tool is None or role not in {'W','A','E'}
            or job.get('experiment_mode') != 'local'):
        return None
    if (outcome.get('native_started') is not True or outcome.get('native_backend') != 'codex'
            or outcome.get('thread_id') != thread
            or outcome.get('thread_bound') is False
            or (outcome.get('technical_diagnostic') or {}).get('original_call_state') == 'not_submitted'):
        return None
    exp_only={key:value for key,value in tool.items() if key!='shell_tool'}
    use_extract=role=='E' or (role=='A' and job.get('purpose')=='worker_consultation')
    use_review=role=='A' and not use_extract
    probe_flag='extract_probe' if use_extract else 'review_probe' if use_review else None
    expected=dict(exp_only,**{probe_flag:True}) if probe_flag else exp_only
    if 'managed_experiment_tool' in outcome:
        original=outcome['managed_experiment_tool']
        if role=='W' and original==tool:return tool
        if original==expected and (probe_flag is None or original.get(probe_flag) is True):
            return expected
        # Older probe outcomes recorded the exp-only identity without its mode.
        if role=='W' or original!=exp_only:return None
    # Legacy managed preparation retained the exact argv. Older launch
    # conditions alone cannot prove that this invocation had the MCP tool.
    if isinstance(legacy_argv,list):
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib
        for index,argument in enumerate(legacy_argv):
            if (index == 0 or legacy_argv[index-1] != '-c' or not isinstance(argument,str)
                    or not argument.startswith('mcp_servers.scid_experiment=')):
                continue
            try:
                server=tomllib.loads(argument)['mcp_servers']['scid_experiment']
            except (ValueError,KeyError,TypeError):
                return None
            if (isinstance(server,dict) and server.get('enabled') is not False
                    and isinstance(server.get('args'),list) and '--launcher' in server['args']):
                flags=server['args']
                if (('--review-probe-only' in flags) != use_review
                        or ('--extract-probe-only' in flags) != use_extract
                        or '--output-repair' in flags):
                    return None
                if '--workspace-shell' in flags:
                    return tool if role=='W' and tool.get('shell_tool')=='shell' else None
                return expected
    return None


def _publish_live_usage(record, meter, observation, *, observed, published):
    """Deduplicate live projections while retaining interrupted-resume facts."""
    # Interrupted continuation reads session_binding from this same slot.
    # Once seen, retain durability even if a later fault removes the binding;
    # otherwise a power loss could resurrect a stale resumable generation.
    # Keep this sticky before attempting a write, including failed replacements.
    if observation.get('session_binding') is not None:
        published['session_binding_seen'] = True
    for name, value in (('usage.json', meter), ('usage-observation.json', observation)):
        if name == 'usage.json' and not observed:
            continue
        # Retain all fields and the same bytes as the durable final publisher.
        payload = json_bytes(value)
        pi_live = previous_pi_live = None
        if name == 'usage-observation.json':
            previous_pi_live = published.get('pi_live_ack')
            if previous_pi_live is not None and previous_pi_live[2] == payload:
                continue
            previous_pi_live = published.pop('pi_live_ack', None)
            delivery = observation.get('metadata_delivery') or {}
            windows = observation.get('context_windows') or {}
            if (observation.get('source') == 'pi_session_usage'
                    and observation.get('coverage') == 'live' and observation.get('reason') is None
                    and not published.get('session_binding_seen')
                    and isinstance(windows, dict) and isinstance(delivery, dict)
                    and windows.get('coverage') == 'live' and windows.get('reason') is None
                    and delivery.get('pending') is False and delivery.get('fault') is None
                    and type(delivery.get('acknowledged')) is int and delivery['acknowledged'] >= 0):
                projection = dict(delivery)
                acknowledged = projection.pop('acknowledged')
                pi_live = (acknowledged, json_bytes(dict(observation, metadata_delivery=projection)), payload)
        if published.get(name) == payload:
            if pi_live is not None:
                published['pi_live_ack'] = pi_live
            continue
        if (pi_live is not None and previous_pi_live is not None
                and pi_live[0] >= previous_pi_live[0] and pi_live[1] == previous_pi_live[1]):
            # The callback publishes before the real ACK. Keep its disk bytes
            # as the successful publication proof; only the in-memory ACK moves.
            # Comparing the latest ACK also makes a later rollback observable.
            published['pi_live_ack'] = pi_live
            continue
        # Replacement can succeed before directory fsync fails. Do not retain
        # an old generation that might no longer describe the durable slot.
        published.pop(name, None)
        replace = (atomic_files.replace_bytes
            if name == 'usage.json' or published.get('session_binding_seen')
            else atomic_files.replace_ephemeral_bytes)
        replace(record / name, payload)
        published[name] = payload
        if pi_live is not None:
            published['pi_live_ack'] = pi_live


def run_native(root: Path, step: int, attempt=0):
    from . import contracts as _contracts, native_execution
    work = workspace(root, step)
    job_path = root / 'jobs' / f'{step:03d}.json'
    producer_sources={}
    job, settings, task, task_policy = _load_published_native_task(root, step, material_sources=producer_sources)
    review_binding = task_policy.pop('review_binding', None)
    record = execution.record(root, step, attempt)
    record.mkdir(parents=True, exist_ok=True)
    native_facts=native_execution.load_native_facts(record,task_ref=record_ref(job_path))
    intent = native_facts['intent']
    from . import author_closeout
    is_author = author_closeout.author_intent(intent)
    interrupt = interrupt_binding(record, step, attempt, intent)
    final_return = control_budget.final_a_return(root, job, intent)
    profile = profiles.validate_intent(settings, job, intent)
    role_settings = backends.role_settings(settings, job=job)
    initial_backend=backends.selected(role_settings)
    initial_backend.validate_profile(profile)
    initial_backend.project_skills(root,role_settings,job)
    namespace_launcher=initial_backend.namespace_launcher(role_settings)
    if job.get('experiment_mode') != settings.get('experiment_mode'):
        raise ValueError('Frozen experiment mode changed')
    experiment_config=None
    worker_options={}
    output_repair=intent.get('output_repair') is not None
    review_probe=_review_probe_intent(job,intent,author=is_author,final_return=final_return is not None)
    extract_probe=_extract_probe_intent(job,intent,author=is_author,final_return=final_return is not None)
    if (review_probe or extract_probe) and not _probe_workspace_allowed(initial_backend.permissions(role_settings)):
        review_probe=False;extract_probe=False
    # Retained outputs and the original client remain available for reading;
    # output-only repair must not renew an active client or expose its bridge.
    if ((job['role']=='W' and job.get('experiment_mode')=='local' and not output_repair)
            or review_probe or extract_probe):
        if is_author:
            existing_cfg=record/'experiment-config.json'
            if existing_cfg.exists():
                experiment_config=read(_contracts.regular(existing_cfg))
        else:
            from . import experiments
            selected=settings.get('execution_config')
            if selected is None:
                review_probe=False;extract_probe=False
            if selected is None:  # Exact pre-selection instances retain the original default.
                executor='local_execution:command'
                configuration=dict(run_argv=[sys.executable],max_seconds=budget_limits.minimum(65,settings['max_seconds']),cwd=str(work))
            else:
                experiments.validate_operator_configuration(selected)
                executor=selected['executor'];configuration=selected['configuration']
            if job['role']=='W' or review_probe or extract_probe:
                experiment_config=experiments.configure(root,step,executor,configuration,work/'work/experiment-config.json',
                    worker_options=worker_options)
            review_probe=review_probe and worker_options.get('review_probe') is True and experiment_config is not None
            extract_probe=extract_probe and worker_options.get('extract_probe') is True and experiment_config is not None
            if job['role']=='A' and not (review_probe or extract_probe):experiment_config=None
            if job['role']=='E' and not extract_probe:experiment_config=None
    origin_intent=intent
    if attempt:
        origin_intent=read(execution.origin(root, step) / 'native-intent.json')
        profiles.validate_intent(settings, job, origin_intent)
    # W statistics reuse this exact node anchor, never a second acceptance clock.
    search_intent = dict(intent, search_slice=intent['budget_slice']) if intent.get('budget_slice') is not None and job.get('search') and job['role'] == 'W' else intent
    pending = record / 'result.pending.json'
    schema_path = execution.origin(root, step) / 'science-result.schema.json'
    backend = backends.selected(role_settings, schema_transport=execution.schema_transport(root, step, attempt))
    backend = backend.for_job(job)
    notice_channel=backend.initial_notice(namespace_launcher)
    notice_helper=None
    operator_source_intent=None
    resume_position = None
    resume_session=None
    consultation_context=None
    if role_settings.get('resume_policy') is not None:
        from . import continuation
        continuation.validate_launcher(root, step)
    startup_retry = bool((intent.get('automatic_recovery') or {}).get('startup_retry'))
    prior_record=None;prior_outcome=None;quota_source=None
    if attempt:
        prior_record=execution.record(root,step,attempt-1)
        if (prior_record/'native-outcome.json').exists():prior_outcome=native_outcome(prior_record)
        if (intent.get('automatic_recovery') is not None
                and (intent.get('continuation_kind')=='automatic_recovery'
                    or intent.get('continuation_kind')=='reentry' and intent.get('context_mode')=='new_context')
                and prior_outcome is not None and prior_outcome.get('terminal_observed') is not True
                and native_recovery.provider_quota_exhausted(prior_outcome.get('native_failure'))):
            if ((intent.get('previous') or {}).get('native-outcome.json')!=record_ref(prior_record/'native-outcome.json')
                    or (intent.get('previous') or {}).get('native-intent.json')!=record_ref(prior_record/'native-intent.json')
                    or intent['automatic_recovery'].get('source_attempt')!=attempt-1):
                raise ValueError('Automatic recovery quota source changed its exact original')
            from . import continuation
            quota_source=dict(outcome_ref=record_ref(prior_record/'native-outcome.json'),
                native_intent_ref=record_ref(prior_record/'native-intent.json'),
                native_failure=prior_outcome['native_failure'])
    if intent.get('continuation_kind') == 'automatic_recovery' and quota_source is None:
        from . import accepted_budget, continuation
        accepted = accepted_budget.native_attempt(root, step, record)
        if accepted is None:
            raise ValueError('Automatic recovery has no accepted budget original')
        continuation.validate_automatic(root, step, intent,
            accepted_intent=accepted['intent'], settings=role_settings, job=job,
            check_current_session=False)
    if intent.get('continuation_kind') == 'operator_resume':
        from . import continuation
        prior=execution.record(root,step,attempt-1)
        accepted_intent=None
        if intent.get('context_mode')=='new_context' and 'science_resume' not in intent:
            from . import accepted_budget
            accepted=accepted_budget.native_attempt(root,step,record)
            if accepted is None:raise ValueError('Operator continuation has no accepted budget original')
            accepted_intent=accepted['intent']
        operator_source_intent=origin_intent if attempt==1 else read(_contracts.regular(prior/'native-intent.json'))
        continuation.validate_operator_resume(root,step,intent,prior,
            source=operator_source_intent,
            outcome=read(_contracts.regular(prior/'native-outcome.json')),
            interrupt=read(_contracts.regular(prior/'interrupt.request')),
            saved_checkpoint=(continuation.stopped_checkpoint(prior)
                if intent.get('context_mode')=='new_context' else None),
            accepted_intent=accepted_intent,policy=role_settings.get('resume_policy') or {})
    home = execution.home_for_launch(root, step, intent=intent, settings=role_settings)
    if not attempt and job.get('worker_continuation') is not None:
        from . import continuation
        consultation_context=continuation.consultation_intent(job,intent,settings=role_settings,backend=backend)
        resume_session=consultation_context.get('session')
        if resume_session is not None:
            # Refresh only mutable native identity at the actual launch boundary.
            # The accepted intent already owns source/advice seal qualification.
            source_work=workspace(root,job['worker_continuation']['requester_step'])
            _resume_session_preflight(root,job,record,intent,role_settings,
                lambda: backend.validate_resume_session(resume_session,source_work,home),direct=True)
    if attempt and intent.get('context_mode') != 'new_context' and not startup_retry and quota_source is None:
        if not backend.supports_resume:
            from .continuation import ResumeUnavailable
            raise ResumeUnavailable('worker_resume_unsupported_backend')
        from .contracts import regular
        if intent.get('continuation_kind') not in {'operator_resume', 'automatic_recovery'}:
            _resume_session_preflight(root,job,record,intent,role_settings,
                lambda: continuation.validate_repair(root, step, intent))
        session = intent['session']
        from . import continuation
        resume_source_work=continuation.consultation_resume_workspace(root,step,intent=intent)
        _resume_session_preflight(root,job,record,intent,role_settings,
            lambda: backend.validate_resume_session(session,resume_source_work,home),
            direct=True)
        resume_session=session
    elif attempt and intent.get('continuation_kind') == 'repair':
        from . import continuation
        _resume_session_preflight(root,job,record,intent,role_settings,
            lambda: continuation.validate_repair(root, step, intent))
    repair_tool=None
    instruction_source=None
    retained_instruction=None
    retained_argv=None
    retained_launch=(_latest_started_thread_launch(root,step,attempt,resume_session,
        prior_record=prior_record,prior_outcome=prior_outcome)
        if resume_session is not None and backend.name=='codex' and attempt else None)
    if (resume_session is not None and backend.name=='codex' and backend.instruction_transport=='developer'
            and retained_launch is not None and retained_launch[2].get('native_backend')=='codex'):
        # New ordinary launches reconstruct their stable role from the frozen
        # job. Old managed launches retained the exact -c values in preparation.
        source=retained_launch[2].get('codex_thread_instruction',retained_launch[0])
        if source=='author' and is_author:retained_instruction=AUTHOR_THREAD_INSTRUCTION
        elif type(source) is int and 0<=source<attempt and not is_author:
            snapshot=execution.record(root,step,source)/'native-execution-permissions.json'
            if snapshot.exists():
                retained_argv=read(_contracts.regular(snapshot)).get('native_argv')
                instruction_source=source
                if isinstance(retained_argv,list):
                    values=[item.partition('=')[2] for flag,item in zip(retained_argv,retained_argv[1:])
                        if flag=='-c' and isinstance(item,str) and item.startswith('developer_instructions=')]
                    if len(values)==1:
                        try:retained_instruction=json.loads(values[0])
                        except ValueError:pass
    available_repair_tool=backend.experiment_tool() if output_repair and retained_launch is not None else None
    if available_repair_tool is not None:
        # Acquire only the most recent actual launch on this verified thread.
        # A prior repair without registration must not borrow an older tool.
        number,source,source_outcome=retained_launch
        legacy_argv=None
        snapshot=source/'native-execution-permissions.json'
        older_probe=(job['role'] in {'A','E'}
            and source_outcome.get('managed_experiment_tool')==dict(server='scid_experiment',tool='exp'))
        if 'managed_experiment_tool' not in source_outcome or older_probe:
            if instruction_source==number:
                legacy_argv=retained_argv
            elif snapshot.exists():
                legacy_argv=read(_contracts.regular(snapshot)).get('native_argv')
        repair_tool=_output_repair_tool(job,resume_session,available_repair_tool,
            source_outcome,legacy_argv=legacy_argv)
    (work / 'artifacts').mkdir(exist_ok=True)
    (work / 'work').mkdir(exist_ok=True)
    budget = usage(root)
    limits = control_budget.snapshot(root, settings)
    rework_entry_seconds=(origin_intent.get('budget_slice') or {}).get('rework_entry_seconds')
    if (job['role']=='W' and attempt==0 and settings.get('node_budget_policy') is None
            and origin_intent.get('budget_slice') is None):
        # Without node slices there is no continuation; keep this invocation's entry sample.
        rework_entry_seconds=limits['seconds_remaining']
    from . import shared_input_views
    shared_input_views.validate_task_from_facts(job,task)
    if job.get('formal_review'):
        from . import formal_review
        task=dict(task,review_instruction=formal_review._contract()['instruction'])
    status=dict(shared_seconds_remaining=None if limits['seconds_remaining'] is None else max(0,int(limits['seconds_remaining'])),
        shared_observed_tokens_remaining=budget_limits.remaining(limits['max_tokens'],budget.get('accounted_tokens',budget['observed_tokens'])))
    from . import budget_notice
    ordinary_w=budget_notice.ordinary_worker(job,intent,author=is_author,final_return=final_return is not None)
    node_budget=(control_budget.advisory_soft_limits(job,intent['budget_slice']['limits'],
        max_seconds=limits.get('max_seconds')) if intent.get('budget_slice') else None)
    if intent.get('budget_slice') and (not ordinary_w or resume_session is None):
        status['node_budget']=node_budget
    remaining=None
    if attempt:
        remaining=dict(previous_consumed_observed_tokens=intent['budget_slice']['previous_tokens'])
        if not ordinary_w:
            remaining.update(remaining_observed_tokens=max(0,node_budget['max_observed_tokens']-intent['budget_slice']['previous_tokens']),
                remaining_active_seconds=max(0.,node_budget['max_seconds']-control_budget._node_duration(root,job,intent,limits)),
                mode='soft_targets')
    command=None;interface=None;managed_launcher=None;managed_tool=None
    if experiment_config is not None:
        interface=experiment_config['execution_interface']
        if review_probe:interface=dict(interface,reviewer_probe_only=True)
        if extract_probe:interface=dict(interface,extract_probe_only=True)
        if 'max_seconds' in worker_options:
            interface=dict(interface,worker_run_max_seconds=worker_options['max_seconds'])
        if 'default_timeout_seconds' in worker_options:
            interface=dict(interface,worker_run_default_timeout_seconds=worker_options['default_timeout_seconds'])
        from . import experiment_client
        from .worker_execution_bridge import SUBMISSION_DIRECTORY
        command=[sys.executable,'-m','scidiscovery.research_loop.worker_execution_bridge','--submission-directory',str(work/SUBMISSION_DIRECTORY)]
        # Local helper waiting does not grant adapter host-handoff support.
        command.append('--same-turn-wait')
        if settings.get('allow_early_receipt') is True and not (review_probe or extract_probe):
            command.append('--allow-early-receipt')
        # Scientific arguments follow this private launcher prefix. They
        # cannot reinterpret the host-bound submission path or permissions.
        rpc_timeout = experiment_client.rpc_timeout_seconds(settings)
        if rpc_timeout > experiment_client.DEFAULT_RPC_TIMEOUT_SECONDS:
            command.append(f'--rpc-timeout-seconds={rpc_timeout}')
        command.append('--')
        if (job['role']=='W' and not is_author) or review_probe or extract_probe:
            managed_launcher=shared_input_views.prepare_experiment_launcher(work,command)
            native_facts=dict(native_facts,experiment_launcher=managed_launcher)
            command=['exp']
            managed_tool=backend.experiment_tool()
            if (review_probe or extract_probe) and managed_tool is not None:
                managed_tool={key:value for key,value in managed_tool.items() if key!='shell_tool'}
    wake_results=None
    if intent.get('execution_wake'):
        from . import managed_wait,continuation
        continuation.validate_wake(root,step,intent,execution.record(root,step,attempt-1),
            chain=execution.records(root,step)[:attempt])
        wake_results=managed_wait.wake_packet(root,job,intent)
    if intent.get('continuation_kind')=='fragment':
        prior=execution.record(root,step,attempt-1)
        if intent['fragment_checkpoint']['path']!=(prior/'checkpoint.json').relative_to(root).as_posix():
            raise ValueError('Native fragment checkpoint changed before launch')
        write_science_resume(work, intent=intent)
    elif _needs_new_context_brief(intent):
        # Replace any older fragment brief; this attempt's frozen brief is current.
        write_science_resume(work, intent=intent)
        if (intent.get('output_repair') is not None or intent.get('work_repair') is not None
                or intent.get('repair_source_projection') is not None):
            write_repair_source_projection(root, step, work, intent, settings=settings,
                prior_records=execution.records(root, step)[:attempt])
    elif intent.get('repair_source_projection') is not None:
        from . import continuation
        raise continuation.ResumeUnavailable('worker_resume_repair_source_unavailable')
    author_limits=None;author=None
    author_context_facts=None
    author_start_seconds=None
    author_start_tokens=None
    if is_author:
        permit,author_context_facts=author_closeout.load_intent_eligibility(root,job,intent,input_policy=task_policy)
        author_start=author_closeout.turn_start_budget(root,job,intent,permit=permit)
        author_start_seconds=author_start['previous_seconds']
        author_start_tokens=author_start['previous_tokens']
        author_limits=dict(max_observed_tokens=permit['max_tokens'],max_seconds=permit['max_seconds'])
        author=dict(facts='work/author-closeout-science.json' if intent.get('worker_view_version')==1 else ('author-closeout-facts.json' if intent.get('author_closeout_facts') is not None else 'work/author-closeout-facts.json'),limits=author_limits)
    mode=control_budget.node_mode(root)
    if (final_return is None and job.get('purpose') is None and not job.get('formal_review')
            and not is_author):
        available=control_budget.execution_available(root,job,limits,budget)
        status['exploration']=dict(observed_tokens_remaining_upper_bound=available['tokens'],
            active_seconds_available=available['seconds'],token_usage_unknown=bool(budget.get('unknown_steps')))
    from . import turn_input
    allow_early_receipt=settings.get('allow_early_receipt') is True
    request_execution_binding_sha256=turn_input.digest(_execution_request_binding(job,intent,interface,
        command,managed_launcher,managed_tool,author=is_author,final_return=final_return is not None,
        allow_early_receipt=allow_early_receipt))
    requester_job=None;requester_outcome=None;delivered_guidance=[];execution_binding_unchanged=False
    response_rules_delivered=False
    if resume_session is not None and job['role']=='W' and not is_author:
        binding=job.get('worker_continuation') if intent.get('worker_continuation') else None
        if binding is not None:
            requester_ref=binding['requester_job']
            requester_job=_contracts.read_job(Path(requester_ref['path']),sources=producer_sources,base=settings)
            if requester_job.get('step')!=binding['requester_step'] or requester_job.get('role')!='W':
                raise ValueError('Delivered requester task changed its qualified binding')
            requester_outcome=read(_contracts.regular(Path(binding['requester_native']['path']).parent/'native-outcome.json'))
        elif (retained_launch is not None and retained_launch[2].get('native_started') is True
                and (retained_launch[2].get('native_activity_observed') is True
                    or retained_launch[2].get('terminal_observed') is True)
                and (retained_launch[2].get('technical_diagnostic') or {}).get('original_call_state')!='not_submitted'):
            requester_job=job;requester_ref=intent['task_ref'];requester_outcome=retained_launch[2]
        if requester_job is not None:
            from . import user_guidance
            with control_budget._ledger_writer_from_base(root,base=settings):
                guidance_current,_=user_guidance.load_binding_facts(root,retained=None)
                delivered_guidance=turn_input.delivered_guidance(root,guidance_current,
                    requester_step=requester_job['step'],task_ref=requester_ref,session=resume_session)
            if isinstance(requester_outcome.get('request_response_binding_sha256'),str):
                # Acquire the exact attesting intent once; a repair or author
                # turn cannot stand in for the original ordinary response menu.
                requester_intent=(read(_contracts.regular(Path(binding['requester_native']['path'])))
                    if binding is not None else origin_intent if retained_launch[0]==0 else
                    operator_source_intent if operator_source_intent is not None and retained_launch[0]==attempt-1 else
                    read(_contracts.regular(retained_launch[1]/'native-intent.json')))
                response_rules_delivered=_delivered_response_rules(requester_job,requester_outcome,
                    resume_session,intent=requester_intent)
            # Reuse only a calibration recorded by the actual delivered call.
            # Legacy, repair and intentionally absent tool registrations do not
            # inherit an ordinary execution binding from equal job settings.
            execution_binding_unchanged=(_delivered_execution_binding_unchanged(job,requester_job,
                requester_outcome,resume_session,request_execution_binding_sha256)
                and (managed_launcher is None or managed_tool is not None))
    response_delivery={}
    prompt,role_instruction,response_schema=render_scientific_request(job,task,intent,backend_name=backend.name,
        instruction_transport=backend.instruction_transport,budget_status=status,remaining=remaining,
        execution_interface=interface,managed_command=command,
        author=author,final_return=final_return is not None,wake_results=wake_results,
        resume_session_accepted=resume_session is not None,managed_launcher=managed_launcher,
        managed_tool=managed_tool,retained_instruction=retained_instruction,
        requester_job=requester_job,delivered_guidance=delivered_guidance,
        allow_early_receipt=allow_early_receipt,
        execution_binding_unchanged=execution_binding_unchanged,
        response_rules_delivered=response_rules_delivered,response_delivery=response_delivery,
        requester_facts_delivered=(requester_outcome is not None
            and isinstance(requester_outcome.get('request_execution_binding_sha256'),str)
            and requester_outcome.get('thread_id')==(resume_session or {}).get('thread_id')
            and requester_outcome.get('native_started') is True
            and (requester_outcome.get('technical_diagnostic') or {}).get('original_call_state')!='not_submitted'
            and (requester_outcome.get('native_activity_observed') is True
                or requester_outcome.get('terminal_observed') is True)))
    if (sys.platform == 'darwin' and job.get('project') is not None
            and not job.get('formal_review') and 'project_view' not in job):
        # Older tasks still describe the physical base and need a path correction.
        prompt = ('Use inputs/project/ as the project base on macOS. Use project/ for the Worker editable '
                  'draft. Managed experiments run in a private project tree. Use relative paths.\n' + prompt)
    if sys.platform == 'darwin' and author_context_facts is not None:
        from .access_plan import AUTHOR_TASK
        prompt = (f'Use {AUTHOR_TASK} for all references to science-task.json in this author turn. '
                  'When inputs/author-parents/NNN/conclusion.json exists, read that Author display for '
                  'inputs/parents/NNN/conclusion.json.\n' + prompt)
    from . import session_store
    session_store.prepare_launch(backend, role_settings, home)
    backend.bind_attempt(home,work,resume_session)
    args=backend.launch(profile,work,pending,schema_path,role_instruction)
    tool_path=None
    if managed_launcher is not None:
        # The host wrapper may need its installation PATH. Codex child shells
        # receive only task tools and known runtimes through their own policy.
        tool_path=str(managed_launcher.parent)+os.pathsep+os.environ.get('PATH','/usr/bin:/bin')
        tool_options=dict(launcher=managed_launcher if managed_tool is not None else None)
        if review_probe and managed_tool is not None:tool_options['review_probe']=True
        if extract_probe and managed_tool is not None:tool_options['extract_probe']=True
        args=backend.experiment_tool_path(args,_experiment_child_path(managed_launcher),**tool_options)
    elif repair_tool is not None:
        args=backend.output_repair_experiment_tool(args,workspace_shell=repair_tool.get('shell_tool')=='shell',
            review_probe=repair_tool.get('review_probe') is True,extract_probe=repair_tool.get('extract_probe') is True)
    if (managed_launcher is None and sys.platform == 'linux' and backend.name == 'codex'
            and backend.standard and venv_root() is not None):
        args=backend.experiment_tool_path(args,_experiment_child_path(None))
    if resume_session is not None:
        args,resume_position=backend.resume(args,profile,work,pending,schema_path,resume_session)
    env = {**os.environ, 'THIN_HWA_ROLE': job['role'], 'THIN_HWA_WORKSPACE': str(work),
           'THIN_HWA_NATIVE_HOME': str(home), 'THIN_HWA_JOB_MANIFEST': str(job_path)}
    backend.apply_home(env,home,isolated=role_settings.get('resume_policy') is not None)
    if managed_launcher is not None:
        env['PATH']=tool_path
    meter_home=backend.actual_home(env,work,home,isolated=role_settings.get('resume_policy') is not None)
    process = None
    progress_observation = progress_summary = None
    process_id = None
    stop = None
    error = None
    native_events = backend.event_selector(source=record/'native.jsonl')
    meter = dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
    observed = False
    terminal_observed = False
    terminal_fault = None
    completed_before = None
    terminal_usage_observed = False
    terminal_usage_missing = False
    terminal_meter = dict(meter)
    context_state = None
    if consultation_context is not None:
        context_state=consultation_context.get('worker_context_state')
    empty_predecessor_context=False
    context_policy = (settings.get('worker_fragment_policy') or {}).get('max_context_windows')
    if attempt:
        # One producer carries consumed context across every continuation kind,
        # including repairs and recovery; none of those grants a fresh cadence.
        if prior_outcome is not None:
            context_state = (prior_outcome.get('metering') or {}).get('context_windows')
            if (intent.get('continuation_kind')=='technical_restart'
                    and native_recovery.never_started(prior_outcome)
                    and isinstance(context_state,dict) and context_state.get('windows_started')==0):
                # The accepted never-submitted predecessor consumed no native
                # context. Preserve all debit facts; its missing capability is
                # rechecked by the new invocation's actual preflight.
                context_state=None
                empty_predecessor_context=True
        else:
            try:
                prior_observation = read_observation(prior_record / 'usage-observation.json')
                if prior_observation is not None:
                    context_state = prior_observation.get('context_windows')
                    if isinstance(context_state, dict):
                        context_state = dict(context_state, coverage='unknown', reason='context_history_unavailable')
            except MetadataUnavailable:context_state = None
        if intent.get('worker_continuation') and origin_intent.get('worker_context_state') is not None:
            context_state=origin_intent['worker_context_state']
        if context_state is None and not empty_predecessor_context:
            context_state = dict(coverage='unknown', windows_started=0, reason='context_history_unavailable')
    live_meter = backend.meter(meter_home, work,
        session=resume_session,
        context_state=context_state)
    context_observation = backend.snapshot_observation(live_meter)
    from .protocol import stage_scope_for_job
    hint_scope=stage_scope_for_job(root,job,task_ref=intent['task_ref'])
    hint_attempt=dict(number=attempt,execution_key=(dict(path=str(record/'native-intent.json'))
        if attempt else intent['task_ref']))
    closeout_preparation_seconds=(control_budget.closeout_state(root)['begin']['preparation_seconds']
        if job.get('purpose')=='closeout' else None)
    final_deadline=control_budget.final_wall_deadline(root,final_return,settings)
    def advice_cut():
        # This invocation already owns its live meter. Load one accepted head
        # and pass that same cut to the budget and advice consumers.
        from . import accepted_budget
        head=accepted_budget.read(root)
        stamp=control_budget.clock_stamp()
        current=head['current_native']
        live=(None if current is None else dict(record=record.relative_to(root).as_posix(),
            meter=meter if observed else None,metering=context_observation,
            outcome_present=False,interrupted=False))
        shared=accepted_budget.usage_from_facts(head,
            job_rows=accepted_budget.load_usage_rows(head),current_native=live)
        cut=control_budget._snapshot(root,head.base,accepted_budget.AcceptedEvents(head),sample_stamp=stamp)
        if final_deadline is not None:
            cut['final_wall_seconds_remaining']=(max(0.,final_deadline['at_boottime']-stamp['at_boottime'])
                if final_deadline['boot_id']==stamp['boot_id'] else 0.)
        research_investment=None
        if job['role']=='W' and not is_author and experiment_config is not None:
            from . import experiment_client, worker_research
            research_investment=worker_research.load_investment(dict(
                record_dir=str(experiment_client._record_directory_from_facts(root,step,job)),scope=hint_scope))
        return cut,dict(settings=settings,head=head,shared=shared,stamp=stamp,
            task=intent['task_ref'],scope=hint_scope,native_attempt=hint_attempt,
            rework_entry_seconds=rework_entry_seconds,
            research_investment=research_investment,
            final_return=final_return,closeout_preparation_seconds=closeout_preparation_seconds)
    # This attempt's callback and poll share one last-successful value per file;
    # final settlement below still publishes its terminal generations directly.
    published_usage = {}
    published_hint = {} if backend.name == 'pi' else None
    def metadata_publication(observation):
        # Native->CONTROL delivery is separate from model-advice delivery. A
        # synchronous source waits for this existing review/admission publisher,
        # not the periodic pipe poll, before allowing its next managed tool.
        nonlocal meter, observed, context_observation, next_hint, hint_dirty
        meter = {key: max(meter[key], observation['tokens'][key]) for key in meter}
        observed = observed or observation['has_observation']
        context_observation = observation
        _publish_live_usage(record, meter, observation, observed=observed, published=published_usage)
        current_limits, current_facts = advice_cut()
        control_budget.write_node_hint(root,job,intent,current_limits,meter,facts=current_facts,observed=observed,
            author_limits=author_limits,author_start_seconds=author_start_seconds,author_start_tokens=author_start_tokens,
            notice_channel=notice_channel,context_observation=observation,published_hint=published_hint)
        next_hint = (published_hint or {}).get('published_at', time.monotonic()) + 5
        hint_dirty = False
    backend.bind_metadata_callback(live_meter, metadata_publication)
    cleanup = None
    thread_id = (intent.get('session') or {}).get('thread_id') if attempt and not startup_retry else None
    native_failures = []
    native_activity_observed = False
    native_thread_event = None
    terminal_final_binding=None
    technical_diagnostic=None
    format_candidate, format_rejected = True, False
    from . import public_output
    public_clean = public_output.cleaner(root, settings)
    scientific_lifetime = ExitStack()
    code_exports = []
    view_enforcement = None
    release_view = None
    turn_input_context = None
    launch_started = False
    launch_failed = False
    bridge_stopped = False
    thread_reported = False
    presubmission_interrupt = None
    def observe_interrupt():
        nonlocal stop
        requested = _interrupt_requested(record, interrupt)
        if requested:
            stop = ('cleanup_unknown' if cleanup == 'cleanup_unknown' else
                stop or terminal_fault or 'operator_interrupt')
        return requested
    try:
        if observe_interrupt():
            presubmission_interrupt = 'before_native_logs'
            raise _OperatorInterrupt('Operator interrupted this exact original before native submission')
        with (record / 'native.jsonl').open('wb') as log, (record / 'native.stderr').open('wb') as err, (record / 'native-public.jsonl').open('w') as public_log:
            if quota_source is not None:
                from .continuation import ResumeUnavailable
                raise ResumeUnavailable('provider_quota_exhausted')
            # Submission happens here, after runner/watchdog startup. Recheck
            # all shared limits; this fresh intent alone is not missing usage.
            limits,advice_facts=advice_cut()
            latest=advice_facts['shared']
            author_expires_first = False
            if is_author and limits.get('wall_deadline_bounded'):
                elapsed = control_budget._node_duration(root,job,intent,limits) - author_start_seconds
                author_expires_first = permit['max_seconds'] - elapsed < limits['seconds_remaining']
            stop = ('wall_limit' if final_return is None and budget_limits.reached(limits['seconds_remaining']) else
                    'usage_unknown' if control_budget.final_a_usage_unknown(final_return, latest, ignore_step=step) else
                    'token_limit' if final_return is None and budget_limits.reached(budget_limits.remaining(
                        limits['max_tokens'],latest.get('accounted_tokens',latest['observed_tokens']))) else None)
            stop = stop or control_budget.node_admission(root, job, ignore_step=step, intent=intent)
            stop = stop or control_budget.stop_node(root, job, intent, limits, meter)
            stop = stop or search.stop_reason(root, job, search_intent, limits, meter)
            if stop:
                write(record / 'usage.json', dict(input_tokens=0, cached_input_tokens=0, output_tokens=0))
                write(record / 'native-outcome.json', dict(returncode=None, stop_reason=stop,
                    native_started=False, usage=usage(root), thread_id=None,
                    limitation='Budget stopped the original intent before native submission.'))
                return
            if role_settings.get('resume_policy') is not None:
                continuation.validate_task(root, step)
            control_budget.write_node_hint(root,job,intent,limits,meter,facts=advice_facts,observed=observed,
                author_limits=author_limits,author_start_seconds=author_start_seconds,author_start_tokens=author_start_tokens,
                notice_channel=notice_channel,context_observation=context_observation,published_hint=published_hint)
            next_hint=(published_hint or {}).get('published_at', time.monotonic())+5
            hint_dirty=False
            from . import shared_input_views
            if notice_channel['reason']=='not_preflighted':
                try:notice_helper=backend.stage_notice(work)
                except (OSError,ValueError):notice_channel['reason']='helper_unavailable'
            limits,advice_facts=advice_cut()
            view_context=_shared_view_context(root,job,intent,limits,final_return=final_return,
                author_permit=permit if is_author else None,author_start_seconds=author_start_seconds)
            turn_input_context=backend.begin_turn_input(root,job,work,attempt,
                task_ref=intent['task_ref'],base=settings)
            view_sources=shared_input_views.load_source_facts(root,job,work,
                native=native_facts,policy=role_settings,context=view_context,
                include_wake=namespace_launcher is None,author_facts=author_context_facts,
                material_sources=producer_sources,review_binding=review_binding,
                input_policy=author_context_facts['input_policy'] if author_context_facts is not None else task_policy)
            selected_code=shared_input_views.materialize_selected_code(root,
                shared_input_views.selected_code_from_facts(view_sources),context=view_context,exports=code_exports)
            if experiment_config is not None and not is_author:
                from . import worker_execution_bridge
                args,launch=backend.prepare_execution(root,step,record,work,meter_home,args,
                    resume_position=resume_position,job=job,intent=intent,settings=role_settings,
                    source_facts=view_sources,selected_code=selected_code,material_sources=producer_sources)
                scientific_lifetime.enter_context(worker_execution_bridge.serve(
                    work/worker_execution_bridge.SUBMISSION_DIRECTORY,work/'work/experiment-config.json',work,
                    launch=launch, diagnostic_clean=public_clean,
                    cancelled=observe_interrupt))
            if namespace_launcher is None:
                view_facts=backend.load_launch_facts(root,job,work,home=meter_home,args=args,context=view_context,
                    selected_code=selected_code,source_facts=view_sources,policy=role_settings)
                view_enforcement = view_facts.get('enforcement')
                release_view = view_facts.get('release_view')
                if notice_helper is not None:
                    def notice_diagnostic(message):
                        err.write(message);err.flush()
                    args,notice_channel=_budget_notice_launch(backend,args,work,attempt,env,view_facts,view_context,
                        diagnostic=notice_diagnostic)
                    view_context.remaining_seconds()
                else:
                    args=backend.wrap_launch(args,view_facts)
                    if view_enforcement == 'mac_codex_exec':
                        env['PATH'] = str(Path(args[0]).parent) + os.pathsep + env.get('PATH', os.defpath)
            else:
                # Registered host preparation/bridge stays in its host view.
                # Its frozen module owns the final scientific namespace seam.
                shared_input_views.ensure_capability(context=view_context)
            if notice_helper is not None:
                limits,advice_facts=advice_cut()
                control_budget.write_node_hint(root,job,intent,limits,meter,facts=advice_facts,observed=observed,
                    author_limits=author_limits,author_start_seconds=author_start_seconds,author_start_tokens=author_start_tokens,
                    notice_channel=notice_channel,context_observation=context_observation,published_hint=published_hint)
            required_context=context_policy is not None and not is_author and checkpoint.ordinary_worker(job)
            if required_context and backend.observation_capability('compactions').get('status')!='supported':
                raise MetadataUnavailable('Frozen context window policy requires native compaction observation')
            backend.configure_observation(live_meter,work,attempt,thread_id,notice_channel,required=required_context)
            context_observation=backend.snapshot_observation(live_meter)
            if observe_interrupt():
                presubmission_interrupt = 'before_native_launch'
                raise _OperatorInterrupt('Operator interrupted this exact original before native submission')
            with shared_input_views.popen_arguments(args) as (launch_args, pass_fds):
                if settings.get('wall_deadline') is not None:
                    # Readonly preparation and hook preflight can cross a hard
                    # boundary after initial admission. This attempt still owns
                    # positive non-submission until the actual Popen below.
                    limits,_=advice_cut()
                    cutoff_reason=(control_budget.exploration_stop(root,job,limits) if final_return is None else
                        'node_slice_time_limit' if budget_limits.reached(limits.get('final_wall_seconds_remaining')) else None)
                    if is_author:
                        elapsed=control_budget._node_duration(root,job,intent,limits)-author_start_seconds
                        if elapsed>=permit['max_seconds'] and (cutoff_reason is None or author_expires_first):
                            cutoff_reason='author_closeout_wall_limit'
                    if cutoff_reason:
                        raise control_budget.NodeBudgetUnavailable(cutoff_reason)
                launch_started = True
                try:
                    process = subprocess.Popen(launch_args, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=err, env=env, start_new_session=True, pass_fds=pass_fds)
                except OSError:
                    # Only Popen itself supplies positive failed-launch proof.
                    # Context-manager entry/exit and later failures retain
                    # their existing unknown-submission meaning.
                    launch_failed = True
                    launch_started = False
                    raise
                progress_observation = _NativeProgress(time.monotonic())
            process_id = runtime.process_identity(process.pid, execution.identity(root, step, attempt), session_child=True)
            write(record / "native-process.json", process_id)
            request = memoryview(backend.request(prompt, profile=profile, work=work, schema=schema_path,formal_review=bool(job.get('formal_review')),response_schema=response_schema))
            # Startup events can fill stdout before the launcher consumes its
            # request. Keep both directions in the same interruptible loop so
            # the existing finite clocks still run while stdin is backpressured.
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                if request:
                    selector.register(process.stdin, selectors.EVENT_WRITE)
                else:
                    process.stdin.close()
                while runtime.poll_session(process) is None or selector.get_map():
                    turn_input_events=[]
                    for key, _ in selector.select(1):
                        if key.fileobj is process.stdin:
                            try:
                                sent = os.write(key.fileobj.fileno(), request[:65536])
                                request = request[sent:]
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                # A launcher may close its request pipe while
                                # still publishing its exact failure/outcome.
                                request = request[:0]
                            if not request:
                                selector.unregister(key.fileobj)
                                key.fileobj.close()
                            continue
                        try:
                            chunk = os.read(key.fileobj.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(key.fileobj)
                            selected_events = native_events.feed(b'', final=True)
                        else:
                            log.write(chunk)
                            log.flush()
                            selected_events = native_events.feed(chunk)
                        for event in selected_events:
                            terminal_binding=backend.terminal_binding(event)
                            terminal_text=backend.terminal_message(event) if terminal_binding is None else None
                            if terminal_binding is not None:
                                terminal_final_binding=terminal_binding
                            elif terminal_text is not None:
                                encoded=terminal_text.encode('utf-8')
                                terminal_final_binding=dict(sha256=hashlib.sha256(encoded).hexdigest(),size_bytes=len(encoded))
                            format_observation=backend.format_observation(event)
                            if format_observation=='rejection': format_rejected=True
                            elif format_observation!='startup' or format_rejected: format_candidate=False
                            for public_event in backend.public_events(event):
                                if public_event['type'] in {'session.started','turn.completed','usage','message'}:
                                    published = public_output.event(public_event, public_clean)
                                    if published is None: continue
                                    public_log.write(json.dumps(published,ensure_ascii=False)+'\n')
                                    public_log.flush()
                            event = backend.event(event)
                            if progress_observation is not None and progress_summary is None:
                                if event.get('progress_limited'):
                                    progress_observation.limit(time.monotonic())
                                if event.get('progress') is not None:
                                    progress_observation.observe(event['progress'], time.monotonic())
                                if event.get('completed') or event.get('terminal_failure'):
                                    progress_summary = progress_observation.snapshot(time.monotonic())
                            if event.get('completed') or event.get('terminal_failure'):
                                backend.retire_turn_input(turn_input_context)
                            if event.get('turn_input') is not None:
                                turn_input_events.append(event['turn_input'])
                            if event.get('transport_diagnostic') is not None:
                                technical_diagnostic=event['transport_diagnostic']
                            if event.get('thread_event') is not None:
                                native_thread_event=event['thread_event']
                            if event.get('failure') is not None:
                                native_failures.append(event['failure'])
                            native_activity_observed = native_activity_observed or bool(event.get('activity'))
                            if event.get('failed') and (terminal_observed
                                    or event.get('terminal_failure')):
                                terminal_fault = terminal_fault or 'native_failure_event'
                            if terminal_observed and ('session' in event or event.get('activity')):
                                terminal_fault = terminal_fault or 'native_activity_after_completion'
                            if terminal_observed and event.get('completed'):
                                terminal_fault = terminal_fault or 'native_completion_duplicated'
                            if 'session' in event:
                                thread_id = event['session']
                                thread_reported = True
                            backend.observe(live_meter,event)
                            if 'result_text' in event:
                                if not isinstance(event['result_text'],str) or 'result' in event:
                                    raise ValueError('Native final text is invalid or ambiguous')
                                # The host publisher retains original UTF-8, including
                                # whitespace, fences and malformed JSON. The native
                                # namespace receives no writable output exception.
                                encoded=event['result_text'].encode('utf-8')
                                descriptor=os.open(pending,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
                                with os.fdopen(descriptor,'wb') as stream:
                                    stream.write(encoded);stream.flush();os.fsync(stream.fileno())
                                terminal_final_binding=dict(sha256=hashlib.sha256(encoded).hexdigest(),size_bytes=len(encoded))
                            if 'result' in event:
                                if not isinstance(event['result'], dict) or pending.exists() or pending.is_symlink():
                                    raise ValueError('Native protocol result is invalid or duplicated')
                                write(pending,event['result'])
                                encoded=pending.read_bytes()
                                terminal_final_binding=dict(sha256=hashlib.sha256(encoded).hexdigest(),size_bytes=len(encoded))
                            if event.get('completed'):
                                if not terminal_observed:completed_before = len(native_failures)
                                terminal_observed = True
                            current = backend.terminal_usage(event,live_meter)
                            if current is not None:
                                # Only one completion can verify this invocation.
                                # Ambiguous duplicates retain an observed lower
                                # bound without counting the same report twice.
                                for key in terminal_meter:
                                    terminal_meter[key] = max(terminal_meter[key], current[key])
                                terminal_usage_observed = True
                                observed = True
                                hint_dirty=True
                            elif event.get('completed'):
                                terminal_usage_missing = True
                    observation = backend.poll_observation(live_meter)
                    for turn_input_event in turn_input_events or [None]:
                        backend.poll_turn_input(turn_input_context,thread=thread_id,
                            turn=observation.get('turn_id'),event=turn_input_event)
                    observe_interrupt()
                    stop = stop or metadata_stop(observation,
                        required=context_policy is not None and not is_author and checkpoint.ordinary_worker(job))
                    if observation.get('context_windows') != context_observation.get('context_windows') or observation.get('context') != context_observation.get('context'):
                        hint_dirty = True
                    context_observation = observation
                    attempt_terminal = terminal_attempt_tokens(terminal_meter, observation)
                    projected = {key: max(attempt_terminal[key], observation['tokens'][key]) for key in meter}
                    if projected != meter:
                        hint_dirty = True
                    meter = projected
                    observed = observed or observation['has_observation']
                    _publish_live_usage(record, meter, observation, observed=observed, published=published_usage)
                    # Pause is a next-node barrier. Accepted work can finish and
                    # seal; it must not become an unknown submission on resume.
                    limits,advice_facts=advice_cut()
                    author_stop = None
                    if is_author:
                        elapsed=control_budget._node_duration(root,job,intent,limits)-author_start_seconds
                        if elapsed>=permit['max_seconds']:
                            author_stop='author_closeout_wall_limit'
                    if author_expires_first:
                        stop = stop or author_stop
                    if final_return is None:
                        stop = stop or control_budget.exploration_stop(root, job, limits)
                    stop = stop or control_budget.stop_node(root, job, intent, limits, meter) or author_stop
                    stop = stop or search.stop_reason(root, job, search_intent, limits, meter)
                    if stop or hint_dirty or time.monotonic()>=next_hint:
                        control_budget.write_node_hint(root,job,intent,limits,meter,facts=advice_facts,observed=observed,
                            author_limits=author_limits,author_start_seconds=author_start_seconds,author_start_tokens=author_start_tokens,
                            notice_channel=notice_channel,context_observation=context_observation,published_hint=published_hint)
                        next_hint=(published_hint or {}).get('published_at', time.monotonic())+5
                        hint_dirty=False
                    if stop:
                        break
    except BaseException as exc:
        error = exc
        from .experiments import UnsupportedExecution
        if launch_failed and isinstance(exc,OSError) and exc.errno==errno.E2BIG:
            error=UnsupportedExecution('Shared input readonly mount plan exceeds the operating system launch capability')
        stop = ('provider_quota_exhausted' if quota_source is not None and process is None
                and isinstance(error,continuation.ResumeUnavailable) and str(error)=='provider_quota_exhausted' else
            error.reason if isinstance(error,control_budget.NodeBudgetUnavailable) and process is None and not launch_started else
            'operator_interrupt' if isinstance(error, _OperatorInterrupt) else
            'native_metadata_unsupported' if isinstance(error, MetadataUnavailable) and process is None else
            'shared_input_view_unsupported' if isinstance(error,UnsupportedExecution) and process is None else
            'native_launch_failed' if launch_failed else 'native_error_unknown')
        if isinstance(error,backends.MetadataPreflightError):
            if notice_channel.get('reason')=='not_preflighted':
                notice_channel=dict(status='unavailable',reason='hook_preflight_unavailable')
            detail=dict(code=error.code,diagnostic=public_clean(str(error),1024))
            if error.session_cleanup_pid is not None:
                # The inventory session may still read the view. No scientific
                # turn started, but the same task cannot restart over a reader.
                cleanup=stop='cleanup_unknown'
                release_view=None
                code_exports=[]
                detail.update(cleanup=cleanup,cleanup_confirmed=False)
            technical_diagnostic=transport_diagnostic(dict(phase='metadata_delivery',
                code='native_metadata_unsupported',original_call_state='not_submitted',
                thread_bound=thread_id is not None,turn_bound=False,public_error=detail))
        if launch_failed:
            from scidiscovery.plugin_runtime.diagnostics import redact
            technical_diagnostic=transport_diagnostic(dict(phase='launch_or_declaration',
                code='native_io_error',original_call_state='not_submitted',
                thread_bound=False,turn_bound=False,
                public_error=dict(code=type(error).__name__,
                    diagnostic=redact(public_clean(str(error),2048)))))
    finally:
        if progress_observation is not None and progress_summary is None:
            progress_summary = progress_observation.snapshot(time.monotonic())
        try:
            backend.end_turn_input(turn_input_context)
        except BaseException as turn_input_error:
            if error is None or isinstance(error,control_budget.NodeBudgetUnavailable):
                error=turn_input_error
                stop='native_error_unknown'
        try:
            scientific_lifetime.close()
            bridge_stopped = True
        except (OSError,ValueError,RuntimeError) as bridge_error:
            error=error or bridge_error
            cleanup='cleanup_unknown';stop='cleanup_unknown'
        if process is not None:
            runtime.stop_session(process, process_id)
            if process_id is not None:
                native_cleanup = runtime.cleanup_owned_group(process_id)
                cleanup = 'cleanup_unknown' if cleanup=='cleanup_unknown' else native_cleanup
                if cleanup == 'cleanup_unknown':
                    stop = 'cleanup_unknown'
            if job.get('experiment_mode')=='local' and job['role']=='W':
                from . import local_experiments
                try:managed_cleanup=local_experiments.cleanup(root,job)
                except (OSError,ValueError,KeyError,TypeError):managed_cleanup='cleanup_unknown'
                configured_local=(experiment_config is not None
                    and experiment_config['execution_interface']['executor']=='local_execution:command')
                managed_stopped=(managed_cleanup=='observed_group_cleaned'
                    or not configured_local and managed_cleanup=='not_applicable'
                    or output_repair and managed_cleanup=='not_configured')
                if not managed_stopped:
                    cleanup='cleanup_unknown';stop='cleanup_unknown'
            if process.stdout is not None:
                process.stdout.close()
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
        if (release_view is not None and bridge_stopped
                and (not launch_started or (process is not None and cleanup == 'observed_group_cleaned'))):
            try:
                release_view(root, work)
            except (OSError, ValueError, RuntimeError) as view_error:
                error = error or view_error
                cleanup = stop = 'cleanup_unknown'
                code_exports = []  # Keep the originals while a binding is uncertain.
        _cleanup_code_exports(root, code_exports, launch_started=launch_started, work=work,
            process=process, cleanup=cleanup, bridge_stopped=bridge_stopped)
    if (isinstance(error,control_budget.NodeBudgetUnavailable) and process is None
            and not launch_started and stop==error.reason and bridge_stopped):
        write(record/'usage.json',dict(input_tokens=0,cached_input_tokens=0,output_tokens=0))
        write(record/'native-outcome.json',dict(returncode=None,stop_reason=stop,native_started=False,
            usage=usage(root),thread_id=None,limitation='Budget stopped the original intent before native submission.'))
        return
    native_failure = backend.combine_failures(native_failures, completed_before=completed_before
        if terminal_observed and process is not None and process.returncode == 0
            and cleanup == 'observed_group_cleaned' else None)
    mechanical_failure = _stopped_process_failure(native_started=process is not None,
        process_id=process_id, returncode=process.returncode if process is not None else None,
        terminal_observed=terminal_observed, native_failure=native_failure,
        error=error, stop=stop, terminal_fault=terminal_fault, cleanup=cleanup,
        technical_diagnostic=technical_diagnostic)
    if mechanical_failure is not None:
        # A stopped real process supplies failure/incompletion even when its
        # stream reported neither. It proves neither rejection nor completion;
        # recovery still requires the original session and all shared gates.
        native_failure = mechanical_failure
        native_failures.append(native_failure)
    if native_failure is not None:terminal_fault = terminal_fault or 'native_failure_event'
    stop = stop or terminal_fault
    if process is not None:
        required_context=context_policy is not None and not is_author and checkpoint.ordinary_worker(job)
        # Every provider reconciles after exit AND group cleanup, even without
        # a context-window policy. Auxiliary shutdown billing is not optional.
        observation = backend.finish_observation(live_meter,required=required_context)
        if required_context:
            stop = stop or metadata_stop(observation, required=True, terminal=True)
        final_usage=backend.terminal_usage(dict(completed=terminal_observed,post_exit=True),live_meter)
        if final_usage is not None:
            terminal_meter={key:max(terminal_meter[key],final_usage[key]) for key in terminal_meter}
            terminal_usage_observed=True
            terminal_usage_missing=False
        observed = observed or observation['has_observation']
        attempt_terminal = terminal_attempt_tokens(terminal_meter, observation)
        meter = {key: max(observation['tokens'][key], attempt_terminal[key]) for key in meter}
        observation.update(live_coverage=observation['coverage'], live_reason=observation['reason'],
                           live_tokens=dict(observation['tokens']))
        if terminal_observed:
            observation['source'] = backend.terminal_source
        if terminal_fault:
            observation.update(coverage='unknown', reason=terminal_fault)
        elif terminal_usage_observed and not terminal_usage_missing:
            mismatch = any(attempt_terminal[key] < meter[key] for key in meter)
            if mismatch or backend.observation_fault(live_meter):
                observation.update(coverage='unknown', reason=backend.observation_fault(live_meter) or 'terminal_usage_below_live_observation')
            else:
                observation.update(coverage='terminal', reason=None, source=backend.terminal_source,
                                   reconciliation=('matched' if observation['tokens'] == attempt_terminal else 'terminal_covers_live')
                                       if observation['has_observation'] else 'terminal_fallback',
                                   unreported_usage=None)
        else:
            observation.update(coverage='unknown', reason=backend.observation_fault(live_meter) or 'terminal_usage_unreported')
        if terminal_usage_observed and not terminal_usage_missing and not terminal_fault:
            backend.retain_terminal(live_meter,observation,terminal_meter)
        if observation.get('subagent_usage_coverage') == 'unknown':
            observation['unreported_usage'] = 'Includes reported subagent requests. Coverage of unreported requests is unknown.'
        observation['tokens'] = dict(meter)
        if observed:
            write(record / 'usage.json', meter)
        write(record / 'usage-observation.json', observation)
    invocation_identity=backend.identity(live_meter, thread_id)
    if launch_failed:
        # No invocation attached to the source session. Its exact identity
        # remains in the accepted intent; this outcome describes this attempt.
        thread_id=None
        invocation_identity=dict(invocation_identity,path=None,session=None)
    original_tool=managed_tool if managed_launcher is not None else repair_tool
    if managed_tool is not None and review_probe:original_tool=dict(managed_tool,review_probe=True)
    if managed_tool is not None and extract_probe:original_tool=dict(managed_tool,extract_probe=True)
    outcome = dict(returncode=process.returncode if process else None, native_started=process is not None,
          stop_reason=stop, usage=usage(root), thread_id=thread_id, cleanup=cleanup,
          terminal_observed=terminal_observed, native_failure=native_failure,
          native_activity_observed=native_activity_observed,
          native_thread_event=native_thread_event,
          native_format_rejected=bool(format_candidate and format_rejected),
          native_identity=invocation_identity,
          native_backend=backend.name,
          managed_experiment_tool=original_tool,
          native_schema_transport=backend.active_schema_transport,
          native_permissions=backend.permissions(role_settings),
          budget_notification=notice_channel,
          metering=backend.snapshot_observation(live_meter) if process is None else observation,
          limitation='Observed token metadata only; running requests and reporting delay are unmeasured.')
    if progress_summary is not None:
        outcome['native_progress'] = progress_summary
    if backend.name=='codex' and backend.instruction_transport=='developer':
        # A legacy source is an attempt number in this job's private records.
        # Never copy a developer instruction into the outcome or public views.
        outcome['codex_thread_instruction']=(instruction_source if instruction_source is not None
            and role_instruction==retained_instruction else 'author'
            if role_instruction==AUTHOR_THREAD_INSTRUCTION else 'role')
    if (record / 'native.jsonl').exists():
        from .native_usage import stream_binding
        outcome['native_stream'] = stream_binding(record / 'native.jsonl')
    if len(native_failures)<=256:
        outcome['terminal_evidence']=dict(version=1,source='native_owner_v1',failures=backend.terminal_failure_evidence(native_failures),
            completed_before=completed_before,
            terminal=terminal_attempt_tokens(terminal_meter,observation) if terminal_usage_observed and process is not None else None,
            thread=thread_id,activity=native_activity_observed,final=terminal_final_binding,
            ambiguous=terminal_fault not in (None,'native_failure_event'))
    outcome['shared_inputs']=dict(enforcement=('registered_final_namespace' if namespace_launcher is not None
        else view_enforcement or 'kernel_readonly_mounts') if process is not None else 'not_started',
        limitation='Same-user host processes and pre-existing writable descriptors remain trusted.')
    if error is not None and process is None:
        outcome['limitation']=str(error)
        if isinstance(error,backends.MetadataPreflightError) and error.session_cleanup_pid is not None:
            # Private diagnostic only. This PID is not an ownership receipt.
            outcome['metadata_session_cleanup_pid']=error.session_cleanup_pid
    if final_return is not None:
        outcome['final_a_completion'] = control_budget.final_a_receipt(final_return, intent, meter if observed else None, outcome['usage'])
    rpc_refused=_presubmission_rpc_rejection(process_started=process is not None,
        launch_failed=launch_failed,thread_reported=thread_reported,native_thread_event=native_thread_event,
        native_activity_observed=native_activity_observed,native_failures=native_failures,native_failure=native_failure,
        technical_diagnostic=technical_diagnostic)
    if (resume_session is not None and (attempt or process is not None) and not launch_failed
            and thread_id != resume_session['thread_id'] and not rpc_refused):
        stop = outcome['stop_reason'] = 'native_thread_changed'
    if (presubmission_interrupt is not None and isinstance(error,_OperatorInterrupt)
            and process is None and not launch_started and stop == 'operator_interrupt'):
        # Exact owner fact: this interrupt was observed before any native
        # process could exist, bound to this attempt's durable request.
        outcome['operator_interrupt']=dict(version=1,position=presubmission_interrupt,request=dict(interrupt))
    if origin_intent.get('worker_continuation') is not None:
        from . import continuation
        planned=dict(origin_intent['worker_continuation'])
        original_thread=(origin_intent.get('session') or {}).get('thread_id')
        if (planned['mode']=='resume_requested' and attempt
                and (resume_session is None or resume_session.get('thread_id')!=original_thread)):
            planned.update(mode='new_context',fallback_reason='consultation_resume_context_replaced')
        verified=False
        if (planned['mode']=='resume_requested' and resume_session is not None
                and process is not None and terminal_observed and not stop):
            try:
                backend.validate_participant_event(native_thread_event,outcome,intent,work)
                verified=True
            except ValueError:
                stop=outcome['stop_reason']='native_consultation_identity_unverified'
        outcome['worker_continuation']=continuation.consultation_outcome(planned,
            resumed=resume_session is not None,verified=verified)
    if (attempt or role_settings.get('resume_policy') is not None or is_author) and process is not None:
        outcome['execution_processes'] = {name: record_ref(record / name) for name in ('runner-process.json', 'native-process.json')}
    if intent.get('budget_slice') is not None:
        try:
            outcome['budget_slice'] = control_budget.node_report(root, job, intent, meter)
            outcome['budget_slice']['usage_observed'] = observed
        except ValueError as failure:
            from . import public_output
            from scidiscovery.plugin_runtime.diagnostics import redact
            note=redact(public_output.cleaner(root,settings)(
                f'Node budget report could not be computed: {type(failure).__name__}: {failure}',2048))
            outcome['budget_slice'] = dict(status='unknown',usage_observed=observed,
                public_error=dict(code=type(failure).__name__,diagnostic=note))
    if search_intent.get('search_slice') is not None:
        try:
            outcome['search_slice'] = search.report(root, job, search_intent, meter)
            if intent.get('budget_slice') is not None:outcome['search_slice'] = outcome['budget_slice']
        except ValueError as failure:
            from . import public_output
            from scidiscovery.plugin_runtime.diagnostics import redact
            note=redact(public_output.cleaner(root,settings)(
                f'Worker search budget report could not be computed: {type(failure).__name__}: {failure}',2048))
            outcome['search_slice'] = dict(status='unknown',usage_observed=observed,
                public_error=dict(code=type(failure).__name__,diagnostic=note))
    if technical_diagnostic is None and stop in {'native_metadata_unavailable','native_metadata_unsupported'}:
        # Required delivery faults are observed by this invocation's metadata
        # owner. Untyped provider failures keep their existing recovery facts;
        # lack of an adapter diagnosis must not invent new acceptance evidence.
        technical_diagnostic=transport_diagnostic(dict(
            phase='metadata_delivery',code=stop,
            # Native process startup alone does not prove request rejection.
            original_call_state='not_submitted' if process is None else
                'terminal' if terminal_observed else 'unknown',
            thread_bound=thread_id is not None,turn_bound=outcome['metering'].get('turn_id') is not None))
    if technical_diagnostic is not None:
        outcome['technical_diagnostic']=technical_diagnostic
    if quota_source is not None and stop=='provider_quota_exhausted':
        outcome['provider_quota_source']=quota_source
    # Retain provider authorship before parsing the scientific final. A malformed
    # response still has its real author; repair must not mint a new identity.
    # The provider consumes this owner's intent/process/terminal facts, not IO.
    backend.retain_participant_evidence(outcome, intent, process_id)
    if (native_activity_observed or terminal_observed) and outcome.get('thread_id'):
        outcome['request_execution_binding_sha256']=request_execution_binding_sha256
        if (outcome.get('native_started') is True
                and (outcome.get('technical_diagnostic') or {}).get('original_call_state')!='not_submitted'):
            outcome.update(response_delivery)
    if error is not None:
        write(record / 'native-outcome.json', outcome)
        raise error
    if stop or process.returncode != 0 or not terminal_observed:
        write(record / 'native-outcome.json', outcome)
        raise RuntimeError('Native work is not a verified terminal result; preserved without replay')
    raw = record / 'science-output.json'
    if pending.is_symlink() or (pending.exists() and not pending.is_file()):
        outcome['output_status'] = 'unsafe'
        write(record / 'native-outcome.json', outcome)
        raise ValueError('Native science output is missing or not a regular file')
    if not pending.exists():
        outcome['output_status'] = 'missing'
        write(record / 'native-outcome.json', outcome)
        raise OutputRepairRequired('missing_output', 'Return complete scientific JSON; preserve original facts/plans/limits. No work this repair turn; reuse prior results/checkpoints only if they exist.')
    os.replace(pending, raw)
    outcome['raw_ref'] = file_ref(raw)
    try:
        original_text = raw.read_text(encoding='utf-8')
        _, normalization = decode_scientific_output(original_text)
        if normalization is not None:
            outcome['scientific_output_normalization'] = normalization
    except MissingScientificReportError:
        outcome['output_status'] = 'report_missing'
    except json.JSONDecodeError:
        pass  # A JSON report attempt remains eligible for syntax/layout repair.
    except UnicodeDecodeError:
        pass  # Preserve the original for the existing bounded output-repair gate.
    finally:
        write(record / 'native-outcome.json', outcome)
    return outcome
