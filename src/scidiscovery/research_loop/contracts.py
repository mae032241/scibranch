"""Thin scientific packets and exact direct-node seals; no MCP dispatch protocol.

Only the controller supplies identities and lineage. Seals bind original paths,
producers and declared sizes, not content fingerprints or scientific validity.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
from urllib.parse import unquote, urlsplit

MAX_RESULT_BYTES = 64_000
MAX_REUSED_INPUTS = 16
MAX_UNRESOLVED_LINKS = 16
REUSE_FRAGMENT = 'reuse-implementation'
COMPILE_STAGING_DIRECTORY = '.scid-compile-staging'
from .protocol import CURRENT
from .instance_owner import effect as owner_effect
from . import atomic_files
from . import guidance, delivery_review, prompts
HANDOFF_PROTOCOL = CURRENT
AUDIT_PROJECTION_VERSION = 1
TASK_VIEW_VERSION = 3
ACTIONS = {
    'H': ('experiment', 'analyze', 'extract', 'wait'),
    'A': ('continue_w', 'revise_h', 'extract', 'wait', 'finish', 'deliver'),
}
MAX_FIXED_RESPONSE_BYTES = 12288
AUTHOR_EVIDENCE_GUIDANCE = guidance.ASSESSMENT_SCOPE
NATIVE_TASK_INSTRUCTION = prompts.load('runtime_protocol', 'native_task_instruction')
PORTFOLIO_RESPONSE = (
    'After W except wait: portfolio_review={main_line:ref|null,reason,discriminating_work:null|{mechanism_refs,question,next_action:continue_w|revise_h|extract}}. '
    'Optional work_updates[{work_ref,action:execute|defer|withdraw,reason}]; omitted=keep. '
    'Execute on work.next_action; continue_w focus in work refs.')
FINAL_COVERAGE_RESPONSE = (
    'finish/deliver: final_coverage[{mechanism_ref,status:deep|screened_pending|ruled_out|unexplored,reason}] for all refs.')
IMPLEMENTATION_REUSE = prompts.load('w_contracts', 'implementation_reuse')
W_IMPLEMENTATION_REUSE = prompts.load('w_contracts', 'worker_implementation_reuse')
STAGE_INTENT_HEADER = 'stage_intent says what happens after this response:\n'
# The same text for every ordinary W task. A Codex developer instruction carries
# it once per thread; the per-task stage_response remains the binding copy.
RESEARCH_MEMORY_RULE = prompts.load('w_contracts', 'research_memory_rule')
MECHANISM_NAMING_RULE = prompts.load('w_contracts', 'mechanism_naming_rule')
# Role-wide W rules, carried once by the instruction channel of every W request.
W_STANDING_RULES = prompts.load('w_contracts', 'w_standing_rules')


ROLE_INSTRUCTIONS = guidance.ADVISORY_WORKER_FIRST


class IncompleteNativeTurnError(ValueError):
    """A terminal native process did not complete cleanly; distinct from integrity tampering."""
    def __init__(self, message, *, inventory=None, record=None, outcome=None):
        super().__init__(message)
        self.inventory = inventory
        self.record = record
        self.outcome = outcome


def implementation_navigation(job):
    """Bounded navigation over this task's already frozen public options."""
    view=job.get('history',{}).get('view',{})
    options=view.get('implementation_options',[])
    ids=[row['id'] for row in options if isinstance(row,dict)
        and isinstance(row.get('id'),str) and row['id'].strip()]
    navigation=['ID preview: '+', '.join(ids[:4])+'.'] if ids else []
    omitted=view.get('implementation_options_omitted_count',0)
    indexes=view.get('indexes',{})
    index=indexes.get('nodes') if isinstance(indexes,dict) else None
    if (type(omitted) is int and omitted>0 and isinstance(index,str)
            and index.startswith(('inputs/history/','inputs/lineage/'))
            and '..' not in PurePosixPath(index).parts):
        navigation.append('More: lineage.indexes.nodes in science-task.json.')
        if index.startswith('inputs/history/nodes/') and index.endswith('/index.json'):
            navigation.append('Read implementations; follow implementations_next_page beside that index. '
                'Follow previous under inputs/history/ for older nodes.')
    elif len(ids)>4:
        navigation.append('More: lineage.implementation_options.')
    return ' '.join(navigation)


def implementation_guidance(job):
    return ' '.join(filter(None,(implementation_navigation(job),IMPLEMENTATION_REUSE)))


def worker_implementation_guidance(job):
    """Offer input selection only when the frozen task can have prior inputs.

    An empty direct preview does not exclude older choices in a nonempty
    historical prefix. This is presentation only; selection acceptance is separate.
    """
    history=job.get('history',{});view=history.get('view',{})
    for source in (job,view):
        omitted=source.get('implementation_options_omitted_count',0)
        if source.get('implementation_options') or type(omitted) is int and omitted>0:
            return W_IMPLEMENTATION_REUSE
    count=history.get('prefix',{}).get('count',view.get('node_count',0))
    if (job.get('selected_inputs') or job.get('material_refs') or history.get('nodes')
            or type(count) is int and count>0):
        return W_IMPLEMENTATION_REUSE
    return ''


def read(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def job_record(job):
    """Canonical private job form; expanded material facts stay operation local."""
    from . import material_references
    return material_references.job_record(job)


def read_job(path, *, sources=None, base=None, source=None):
    """Own one current job read and explicitly resolve its selected material lists."""
    from . import handoff_state, originals
    path = Path(path)
    root = originals.context_root(source) if source is not None else path.parent.parent
    return handoff_state.material_inputs(root, read(regular(path)),
        sources={} if sources is None else sources, base=base, source=source)


def task_paths(root, step):
    root = Path(root)
    work = workspace(root, step)
    return dict(job=root/'jobs'/f'{step:03d}.json',
        science_task=work/'science-task.json',
        result_schema=host_record(work)/'science-result.schema.json')


def task_seal(root, step):
    """Freeze the three completed task originals at their publication boundary."""
    seal = {}
    for name, path in task_paths(root, step).items():
        payload = regular(path).read_bytes()
        seal[name] = dict(path=record_path(path), size_bytes=len(payload),
            content_sha256=hashlib.sha256(payload).hexdigest())
    return seal


def read_accepted_task(root, step, *, head,
        members=('job', 'science_task', 'result_schema')):
    """Acquire only the requested sealed members from one accepted observation."""
    current = head.get('current_job')
    row = current if current is not None and current['step'] == step else head.row(f'job/{step:03d}')
    seal = None if row is None else row.get('task_seal')
    paths = task_paths(Path(root), step)
    logical = task_paths(Path(head['logical_root']), step)
    if (not isinstance(seal, dict) or set(seal) != set(paths)
            or row.get('job_accept_ref') is None):
        raise ValueError('Accepted scientific task requires its task seal and job_accept reference')
    if row['job_ref'] != dict(path=str(logical['job'])):
        raise ValueError('Accepted scientific task changed its exact job path')
    values = {}
    for name in members:
        if name not in paths:
            raise ValueError('Unknown scientific task seal member')
        expected = seal[name]
        if (not isinstance(expected, dict)
                or set(expected) != {'path', 'size_bytes', 'content_sha256'}
                or expected['path'] != str(logical[name])
                or type(expected['size_bytes']) is not int or expected['size_bytes'] < 0):
            raise ValueError('Accepted scientific task seal changed its exact member')
        payload = regular(paths[name]).read_bytes()
        if (len(payload) != expected['size_bytes']
                or hashlib.sha256(payload).hexdigest() != expected['content_sha256']):
            raise ValueError('Accepted scientific task seal changed')
        values[name] = json.loads(payload)
    if 'job' in values and (values['job'].get('step') != step
            or type(values['job'].get('step')) is not int
            or values['job'].get('role') != row.get('role')
            or row.get('step') != step):
        raise ValueError('Accepted scientific task changed its exact step or role')
    return values


def read_accepted_job(root, step, *, head):
    return read_accepted_task(root, step, head=head, members=('job',))['job']


def publish_task(root, job, *, science_task, result_schema, facts, guidance_current,
        schema_publisher=None):
    """Publish drafts in dependency order, then accept once under the held writer."""
    from . import accepted_budget
    step = job['step']
    values = dict(science_task=science_task, result_schema=result_schema, job=job_record(job))
    paths = task_paths(root, step)
    if facts['prior'] is not None:
        frozen = read_accepted_task(root, step, head=facts['state'])
        if frozen['job'] != values['job']:
            raise ValueError('Frozen scientific task changed')
    else:
        for name, value in values.items():
            path = paths[name]
            if path.exists():
                if read(regular(path)) == value:
                    continue
                # An unpublished draft has no authority and may be rebuilt.
                path.unlink()
            if name == 'result_schema' and schema_publisher is not None:
                schema_publisher(path, value)
            else:
                write(path, value)
    return accepted_budget.accept_job_from_facts(root, step, job, facts=facts,
        guidance_current=guidance_current,
        seal=(None if facts['prior'] is not None else task_seal(root, step)))


def native_outcome(record, *, original_record=None, output_path=None):
    """Acquire this exact owner's compact facts once; never rewrite originals."""
    from . import backends
    record=Path(record)
    outcome=read(regular(record/'native-outcome.json'))
    if not isinstance(outcome, dict):
        raise ValueError('Native outcome original must be an object')
    if not _native_outcome_candidate(outcome):return outcome
    try:
        meter=read(regular(record/'usage.json'))
        evidence=backends.outcome_provider(outcome).acquire_terminal_evidence(record,outcome,output_path=output_path)
    except (OSError,ValueError,TypeError,KeyError,UnicodeError,RecursionError):return outcome
    return _native_outcome(record,outcome,meter=meter,terminal_evidence=evidence,
        original_record=original_record,output_path=output_path)


def _native_outcome_candidate(outcome):
    from . import backends
    try:return backends.outcome_provider(outcome).terminal_reconciliation_candidate(outcome)
    except (ValueError,TypeError,KeyError):return False


def _native_outcome(record,outcome,*,meter,original_record=None,output_path=None,terminal_evidence=None):
    """Pure interpretation of already-produced facts; absent facts stay unknown.

    The producer owns exact output acquisition. Consumers must pass that small
    evidence value explicitly and never reopen the native stream or final bytes.
    ``output_path`` remains a compatibility argument and confers no evidence.
    """
    from . import backends
    if not _native_outcome_candidate(outcome):return outcome
    try:
        return backends.outcome_provider(outcome).reconcile_terminal(outcome,meter=meter,
            evidence=terminal_evidence,original_record=Path(original_record or record))
    except (ValueError,TypeError,KeyError,UnicodeError,RecursionError):return outcome


class MissingScientificReportError(json.JSONDecodeError):
    """The authored final contains no JSON report attempt."""


def decode_scientific_output(text: str):
    """Parse one authored object, allowing only an outer BOM or whole JSON fence."""
    text = text.strip()
    normalization = []
    if text.startswith('\ufeff'):
        text = text[1:].strip()
        normalization.append('bom')
    fenced = re.fullmatch(r'```(?:json)?\r?\n(.*?)\r?\n```', text, re.DOTALL)
    if fenced is not None:
        text = fenced[1]
        normalization.append('fenced')
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        if (text.startswith(('{', '[')) or fenced is not None
                or re.search(r'(?m)^[ \t]*(?:```json[ \t]*\r?$|\{)', text)):
            raise
        raise MissingScientificReportError(error.msg, error.doc, error.pos) from error
    if not isinstance(value, dict):
        raise json.JSONDecodeError('Scientific output must be one JSON object', text, 0)
    return value, '+'.join(normalization) or None


def read_scientific_source(path: Path, *, evidence=None):
    """Read one original once, retaining its exact text and parsed author view."""
    if evidence is None:text = path.read_text(encoding='utf-8')
    else:
        import hashlib
        data=path.read_bytes()
        evidence['raw_sha256']=hashlib.sha256(data).hexdigest()
        text=data.decode('utf-8').replace('\r\n','\n').replace('\r','\n')
    payload, normalization = decode_scientific_output(text)
    return dict(raw_text=text, payload=payload, normalization=normalization)


def read_scientific_output(path: Path):
    """Read syntax only; sealed conclusions retain their accepted interpretation."""
    return read_scientific_source(path)['payload']


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def write(path: Path, value):
    atomic_files.replace_bytes(path, json_bytes(value))


_record_writers = ContextVar('scid_record_writers', default={})


@contextmanager
def record_writer(record_root, *, blocking=True, exclusive=False):
    """Cooperative managed-record write lease; lifecycle readers take exclusive.

    Callers first hold the instance effect gate. The shared lease covers the
    existing node/admission and adapter locks; snapshots use exclusive=True.
    """
    from scidiscovery import archive_io as files
    root = files.check_path(Path(record_root).absolute())
    key = str(root)
    held = _record_writers.get()
    if key in held:
        if exclusive and not held[key]:
            raise ValueError('A shared managed record lease cannot be upgraded')
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'record-writer.lock'
    descriptor = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('Managed record lease is not a regular file')
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, mode | (0 if blocking else fcntl.LOCK_NB))
        token = _record_writers.set(dict(held, **{key: exclusive}))
        try:
            yield
        finally:
            _record_writers.reset(token)
    finally:
        os.close(descriptor)


def record_path(path):
    path = Path(path).absolute()
    if path.resolve() != path or any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError('Exact original path without links required')
    regular(path)
    return str(path)


def record_ref(path):
    """Reference one exact control record; never read scientific payloads."""
    return dict(path=record_path(path))


def file_ref(path):
    """Locate a declared original; this is not a content fingerprint."""
    path = Path(record_path(path))
    return dict(path=str(path), size_bytes=path.stat().st_size)


def settings(root: Path, job=None):
    root = Path(root)
    if job is not None:
        from . import accepted_budget
        base = settings(root)
        needs_head = (job.get('configuration_revision') is not None
            or not job.get('fork_source') and type(job.get('step')) is int and job['step'] > 0)
        head = accepted_budget.load(root, base=base) if needs_head else None
        return settings_for_job(root, job, base=base, head=head)
    path = regular(root / 'settings.json')
    identity = read(regular(root / 'settings-identity.json'))
    # Parse the exact frozen control locator. No content fingerprint is computed.
    data = path.read_bytes()
    if {key:value for key,value in identity.items() if key!='cold_owner'} != dict(path='settings.json'):
        raise ValueError('Frozen instance settings changed')
    return json.loads(data)


def settings_for_job(root, job, *, base, head):
    """Select one exact policy using the operation owner's existing facts."""
    from . import originals, configuration_updates
    if not job.get('fork_source') and type(job.get('step')) is int and job['step'] > 0:
        if head is None:
            raise ValueError('Exact job policy selection requires its accepted head')
        source = originals.inherited_source_from_head(root, job['step'], head=head)
        if source is not None:
            return originals.source_settings(source)
    return configuration_updates.policy_for_job(root, job, base=base, head=head)


def workspace(root: Path, step: int):
    return root / 'project/nodes' / f'{step:03d}'


def host_record(work: Path):
    return work.parents[2] / 'native-evidence' / work.name


def regular(path: Path, *, limit=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an original regular file')
    if limit is not None and path.stat().st_size > limit:
        raise ValueError('File exceeds its declared byte budget')
    return path


def output_quota_exceeded(policy, sizes):
    """Legacy byte-quota compatibility; complete original files have no byte cap."""
    for size in sizes:
        if type(size) is not int or size<0:raise ValueError('Original material size must be a nonnegative integer')
    return False


def actions(role,protocol=CURRENT,*,audit_enabled=True,review_enabled=False):
    from .protocol import _current
    _current(protocol,'Scientific result schema')
    choices = (*ACTIONS[role],'audit') if role=='A' and audit_enabled else ACTIONS.get(role,())
    return (*choices, 'formal_review') if role=='A' and review_enabled else choices


def response_options(job, *, author_closeout=False):
    return dict(formal_review=bool(job.get('formal_review')), review_enabled=not guidance.advisory_assessment(job) and job.get('purpose')!='worker_consultation' and job.get('formal_review_version')==1 and job.get('formal_review_choices',{}).get('launcher_supported',True),
        final_only=job.get('final_only',False), final_delivery=bool((job.get('delivery_sources') or {}).get('items')),
        auxiliary_fields=job.get('scientific_response_fields'),
        final_decline=bool(job.get('final_only')),
        worker_consultation_question=True,
        optional_worker_summary=job.get('optional_worker_summary') is True and not author_closeout,
        advisory_assessment=guidance.advisory_assessment(job),
        worker_consultation_wait=(job.get('purpose')=='worker_consultation' and job['role']=='H'
            and job.get('worker_consultation_action')=='wait'),
        worker_evidence_consultation=(guidance.purpose(job)=='research' and delivery_review.scope(job) is None
            and not any(job.get(key) for key in ('engineering_repair','author_correction','correction_request'))),
        worker_review_consultation=job.get('worker_review_consultation', True) is True,
        delivery_review=(delivery_review.binding(job) or {}).get('corrections_used') if delivery_review.scope(job)=='delivery_review' else None,
        delivery_rework_closed=delivery_review.rework_reason(job) is not None,
        delivery_resume_closed=(delivery_review.scope(job)=='delivery_review'
            and delivery_review.rework_reason(job,action='resume_research') is not None),
        delivery_correction=delivery_review.scope(job)=='delivery_correction')


def response_fields(job, policy):
    """Actual optional consumers of this task, frozen with its existing job."""
    fields=[];ordinary=guidance.purpose(job)=='assessment'
    if job.get('search') is not None and job['role'] in {'H','W'}:
        fields.append('search_plan')
    if job['role']=='A' and (ordinary or delivery_review.scope(job)=='delivery_review'):
        if policy.get('correction_policy') is not None:fields.append('progress_assessment')
        fields.append('decision_request')
        if job.get('supervision_request') is not None:fields.append('supervision_result')
    if guidance.advisory_assessment(job):
        fields=[field for field in fields if field not in {'progress_assessment','decision_request'}]
        fields.append('decision_request')
        if job.get('supervision_request') is not None and 'supervision_result' not in fields:fields.append('supervision_result')
    if job['role']=='W':
        fields.append('research_memory')
        from . import worker_delivery
        if worker_delivery.applicable(job):fields.append('mechanism_findings')
        if job.get('candidate_nomination_mechanisms'):fields.append('candidate_nominations')
    return fields


def supervision_binding(value, *, step, research_strategy_version=None, supervision_policy_version=None, supervision_budget_basis=None):
    """Copy the public host-frozen direction scope; consume no external facts."""
    keys={'version','cutoff','due_reasons','budget_fraction','automatic','final',
        'adaptive_cutoff','policy_version','source_w','budget_scope','review_kind',
        'reflection_scope','investment_cutoff'}
    if (research_strategy_version not in (None,3) or supervision_policy_version not in (None,4)
            or not isinstance(value,dict) or set(value)!=keys
            or type(value['version']) is not int or value['version']!=1):
        raise ValueError('Current adaptive reflection request required')
    if (type(value.get('policy_version')) is not int or value['policy_version']!=4
            or type(value.get('source_w')) is not int
            or not 0<value['source_w']<step):
        raise ValueError('Adaptive reflection requires its exact accepted W source')
    from . import supervision
    scope=value['budget_scope']
    if (not isinstance(scope,dict) or set(scope)!={'tokens','seconds','limits','complete'}
            or not isinstance(scope['limits'],dict) or set(scope['limits'])!={'tokens','seconds'}
            or not isinstance(scope['complete'],dict) or set(scope['complete'])!={'tokens','seconds'}
            or not any(limit is not None for limit in scope['limits'].values())
            or any(type(scope['complete'][name]) is not bool
                or scope[name] is not None and supervision._fraction(scope[name]) is None
                or scope['limits'][name] is not None and (supervision._fraction(scope['limits'][name]) is None
                    or scope['limits'][name]<=0) for name in ('tokens','seconds'))):
        raise ValueError('Adaptive reflection requires original raw budget dimensions and coverage')
    if supervision_budget_basis is not None and scope['limits']!=dict(
            tokens=supervision_budget_basis['max_tokens'],seconds=supervision_budget_basis['max_seconds']):
        raise ValueError('Adaptive reflection changed its original shared budget limits')
    adaptive=value['adaptive_cutoff']
    if (not isinstance(adaptive,dict) or set(adaptive)!={'question_revision','receipts'}
            or any(type(n) is not int or n<0 for n in adaptive.values())):
        raise ValueError('Adaptive reflection cutoff is invalid')
    cutoff=value['cutoff']
    if (not isinstance(cutoff,dict) or set(cutoff)!={'total_rounds','source_step','round_id'}
            or type(cutoff['total_rounds']) is not int or cutoff['total_rounds']<0
            or cutoff['source_step'] is not None and (type(cutoff['source_step']) is not int or not 0<=cutoff['source_step']<step)
            or cutoff['round_id'] is not None and (not isinstance(cutoff['round_id'],str) or not cutoff['round_id'].strip())
            or not isinstance(value['due_reasons'],list)
            or any(not isinstance(reason,str) or not reason.strip() for reason in value['due_reasons'])
            or value['budget_fraction'] is not None and (type(value['budget_fraction']) not in (int,float)
                or not 0<=value['budget_fraction']<float('inf'))
            or any(type(value[key]) is not bool for key in ('automatic','final'))
            or 'investment_cutoff' in value and (type(value['investment_cutoff']) is not int or value['investment_cutoff']<0)
            or (value.get('reflection_scope')!='worker_question_clues_evidence'
                or value.get('review_kind')!=('final_assessment' if value['final'] else 'ordinary_reflection'))
            or not json_field_representable('supervision_request',value)):
        raise ValueError('Direction supervision request is invalid')
    return dict(value,cutoff=dict(cutoff),due_reasons=list(value['due_reasons']),
        adaptive_cutoff=dict(value['adaptive_cutoff']),budget_scope=copy.deepcopy(value['budget_scope']))


def result_schema(role: str,protocol=CURRENT,comparison=False,*,formal_review=False,review_enabled=False,final_only=False,final_delivery=False,auxiliary_fields=None,final_decline=False,delivery_review=None,delivery_rework_closed=False,delivery_resume_closed=False,delivery_correction=False,worker_consultation_question=False,advisory_assessment=False,worker_evidence_consultation=False,worker_review_consultation=True,worker_consultation_wait=False,optional_worker_summary=False):
    """Required transport fields only; authored scientific content stays open."""
    from .protocol import _current
    _current(protocol,'Scientific result schema')
    if role not in ROLE_INSTRUCTIONS:raise ValueError('Unknown scientific role')
    if formal_review:
        from . import formal_review as review
        return review.schema()
    properties=dict(summary=dict(type='string'),scientific_result=dict(type='string'),
        limitations=dict(type='array',items=dict(type='string')))
    if role in ACTIONS:
        choices=list(actions(role,review_enabled=review_enabled))
        if role=='H' and worker_consultation_wait:choices=['wait']
        if advisory_assessment:choices=[choice for choice in choices if choice=='continue_w']
        if final_only:choices=(['deliver','finish'] if final_delivery else ['finish']) if final_decline else ['deliver'] if final_delivery else ['finish']
        elif delivery_review is not None:choices=(['deliver','finish'] if delivery_rework_closed else
            ['deliver','finish']+([] if delivery_resume_closed else ['resume_research'])
            +(['continue_w'] if delivery_review==0 else []))
        properties.update(next_action=dict(type='string',enum=choices),route_reason=dict(type='string'))
        if role=='A' and 'deliver' in choices:
            properties['candidate_recommendation']=dict(type=['string','null'])
    if role=='W':
        properties['stage_intent']=dict(type='string',enum=['continue','handoff','decision'] if delivery_correction else ['continue','handoff','revise_h',*(['review'] if worker_review_consultation else []),*(['extract'] if worker_evidence_consultation else []),'decision'])
        if delivery_correction:properties['search_plan']=dict(type='null')
        if worker_evidence_consultation:
            properties['consultation_question']=dict(type=['string','null'])
    optional={'consultation_question','candidate_recommendation'}
    if role=='W' and optional_worker_summary:
        optional.add('summary')
        properties['scientific_result']['pattern']=r'\S'
    if delivery_correction:optional.add('search_plan')
    required=[key for key in properties if key not in optional]
    return dict(type='object',properties=properties,required=required,additionalProperties=True)


def response_instructions(job):
    """The current fixed output instructions shown in the scientific task."""
    fields=dict(implementation_reuse=implementation_guidance(job))
    contract=job['role_purpose_instruction'] if 'role_purpose_instruction' in job else guidance.role_contract(job)
    if contract:fields['role_contract']=contract
    if job.get('formal_review'):
        fields['final_response']=list(result_schema(job['role'],job['handoff_protocol'],
            'selection' in job,**response_options(job))['properties'])
    if job.get('search') is not None and job['role']=='H':
        fields['breadth_response']=(
            'search_plan:commitments[{label,existing_ref?}],focus?{index:1-based|null,action:screen|improve}; null=breadth; omissions retain.'
            ' index:null+screen=breadth; focus:null=keep.'
            ' Experiment needs top-level search_plan commitments+focus if none retained.')
    if job.get('purpose')=='worker_consultation' or guidance.advisory_assessment(job):
        fields['implementation_reuse']=('The requesting W input materials and implementation selection carry forward unchanged. '
            'Consultation implementation_selection is retained as authored text only; it cannot clear or replace those inputs.')
    elif job['role']=='A':
        fields.pop('implementation_reuse')
    if job['role']=='A' and job.get('purpose')!='worker_consultation':
        if not job.get('final_only') or (job.get('delivery_sources') or {}).get('items'):
            fields['delivery_selection']=('To deliver, put only one exact existing candidate ID or listed reference in candidate_recommendation; put rationale in route_reason, and state any gaps in '
                'outputs or receipts; a delivery with stated gaps is acceptable.')
        if job.get('purpose')=='closeout':
            fields['closeout_response']=('This is the final step: choose one of the action options. No new work or audit is possible.'
                if job.get('final_only') else 'This is closeout: choose deliver, audit, finish or wait. No new exploration is possible.')
    elif job['role']=='W':
        fields.pop('implementation_reuse')
        navigation=implementation_navigation(job)
        if navigation:fields['implementation_navigation']=navigation
        implementation_reuse=worker_implementation_guidance(job)
        context=(job.get('worker_fragment_policy') or {}).get('context')
        options=response_options(job)
        ordinary_research=options['worker_evidence_consultation']
        review_consult=options['worker_review_consultation']
        consult_intents='/'.join(('revise_h',*(['review'] if review_consult else []),*(['extract'] if ordinary_research else [])))
        fields['stage_response']=(STAGE_INTENT_HEADER
            +'continue=keep working; handoff=new W from research_memory; revise_h=ask H; '
            +('review=scoped A advice; ' if review_consult else '')
            +('extract=ask E; ' if ordinary_research else '')
            +('decision=submit your final deliverable. ' if job.get('worker_delivery_owner') is True
                else 'decision=final A before delivery. ')
            +consult_intents
            +' require a nonblank consultation_question. Replies return as advice.\n'
            +(implementation_reuse+'\n' if implementation_reuse else '')
            +RESEARCH_MEMORY_RULE+'\n'
            'Continuation context: '+(context if isinstance(context,str) else json.dumps(context,ensure_ascii=False,separators=(',',':'))
                if job.get('worker_fragment_policy') else 'unavailable')
            +'.'
            +(' For decision, name the registered, self-contained candidate and intended use in scientific_result; cite exact originals, '
                'comparisons, conditions and metric computation to reproduce key claims. State gaps and limits; '
                'if none is deliverable, report why. Put scoped advice questions in consultation_question.'
                if ordinary_research and job.get('worker_delivery_owner') is True else
                ' For whole-package delivery readiness, use decision even with unresolved concerns. Nominate the '
                'preferred candidate and intended use in scientific_result; give decisive comparisons with conditions and metrics. In '
                'scientific_result and limitations, cite open concerns with exact evidence and what would change your next step. '
                'For scoped advice, put the concrete gap in consultation_question.' if ordinary_research else ''))
        from . import worker_research
        if worker_research.applicable(job) and type(job.get('step')) is int:
            prefix=f'w{job["step"]:03d}.'
            # The naming rule itself is role-wide: MECHANISM_NAMING_RULE.
            fields['mechanism_identity']=('New declare/merge mechanism_ref prefix: '+prefix
                +' then an ASCII letter (for example '+prefix+'m1 or '+prefix+'control_test).')
    scoped=delivery_review.binding(job)
    if scoped is not None and scoped['kind']=='delivery_review':
        fields['delivery_selection']=('deliver accepts one exact existing candidate: put only its ID or listed reference in candidate_recommendation and rationale in route_reason. '
            'Only deliver authorises that exact candidate. '
            'finish declines every candidate: give no recommendation and state the limits truthfully. '
            "Use resume_research when the role contract's material return criterion is met. This returns to ordinary W research. "
            'Give decision_request {decision:candidate|mechanism|compliance,question,change_criterion}; both texts nonblank. '
            'An empty eligible mechanism set prevents only new managed execution. '
            +('Reserve continue_w for one bounded evidence check whose result A must assess before choosing further work. '
              'Use the same decision_request shape and existing correction scope. W may read retained evidence and use '
              'only already-frozen active mechanisms; no declarations or H/A/E.' if scoped['corrections_used']==0 else
              'The one bounded correction has been used. Further work meeting the return criterion requires resume_research.'))
        if delivery_review.rework_reason(job) is not None:
            fields['delivery_selection']=('This review permits only deliver or finish: the frozen rework window '
                'or research-return ceiling is reached. deliver accepts one exact existing candidate with '
                'only its ID or listed reference in candidate_recommendation and rationale in route_reason; finish declines every candidate with no recommendation. '
                'Decide from retained originals and state unmet criteria and limitations truthfully.')
        elif delivery_review.rework_reason(job,action='resume_research') is not None:
            fields['delivery_selection']=('Full resume_research is closed by the frozen rework window. '
                'Choose deliver for one exact existing candidate, finish to decline all candidates, or continue_w '
                'for one bounded correction. Put only the candidate ID or listed reference in '
                'candidate_recommendation for deliver and rationale in route_reason; give no recommendation for finish. '
                'continue_w requires decision_request {decision:candidate|mechanism|compliance,question,change_criterion}; '
                'both texts nonblank. Use only already-frozen active mechanisms; no declarations or H/A/E. '
                'Retain unmet criteria and limitations truthfully.')
    elif scoped is not None:
        fields.pop('breadth_response',None)
        fields['stage_response']=(STAGE_INTENT_HEADER
            +'  continue: you keep working on this same correction.\n'
            '  handoff: a new W context takes over this exact gap.\n'
            +('  decision: submit the corrected deliverable and exact evidence.\n'
                if job.get('worker_delivery_owner') is True else
                '  decision: return to the final A for its one reassessment.\n')
            +'You choose methods within the existing authorisation; leave search_plan null or omitted.\n'
            +IMPLEMENTATION_REUSE)
    if guidance.advisory_assessment(job):
        fields.pop('delivery_selection',None)
    return fields


def scientific_field(job, payload, field):
    """Read only enabled consumer input; extra authored keys remain untouched."""
    enabled=job.get('scientific_response_fields')
    if enabled is not None and field not in enabled:return None
    value=payload.get(field)
    if value is None or not json_field_representable(field,value):return None
    if field=='progress_assessment':
        return dict(verdict=value['verdict']) if (isinstance(value,dict) and isinstance(value.get('verdict'),str)
            and value['verdict'] in {'progress','no_progress','unknown'}) else None
    if field=='decision_request':
        return value if (isinstance(value,dict) and isinstance(value.get('decision'),str)
            and value['decision'] in {'candidate','mechanism','compliance'}
            and all(isinstance(value.get(key),str) for key in ('question','change_criterion'))) else None
    if field=='supervision_result':
        return value if isinstance(value,str) and value in {'continue_existing','request_evidence','finalize'} else None
    if field=='exploration_rounds':
        return value if isinstance(value,list) else None
    if field=='candidate_nominations':return value
    if field=='research_memory':return value if isinstance(value,dict) else None
    if field in {'search_plan','search_review','candidate_comparison','portfolio_review','selection_explanation'}:
        return value if isinstance(value,dict) else None
    if field in {'mechanism_findings','final_coverage'}:
        return value if isinstance(value,list) else None
    return value


def scientific_diagnostics(job, payload):
    return [dict(code='scientific_field_unresolved',subject=field)
        for field in job.get('scientific_response_fields',[])
        if field!='exploration_rounds'
        if payload.get(field) is not None and scientific_field(job,payload,field) is None]


def science_payload(path: Path, role: str, protocol=CURRENT, comparison=False,*,formal_review=False,review_enabled=False,final_only=False,final_delivery=False,auxiliary_fields=None,final_decline=False,delivery_review=None,delivery_rework_closed=False,delivery_resume_closed=False,delivery_correction=False,worker_consultation_question=False,advisory_assessment=False,worker_evidence_consultation=False,worker_review_consultation=True,worker_consultation_wait=False,optional_worker_summary=False,source_evidence=None):
    import jsonschema
    from .output_repair import OutputRepairRequired
    original = regular(path)
    try:
        value = (read_scientific_output(original) if source_evidence is None
            else read_scientific_source(original,evidence=source_evidence)['payload'])
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise OutputRepairRequired('invalid_json', 'Return one complete valid JSON object matching final_response; repair syntax only, preserving original scientific facts/plans/limits. Reuse prior results only if they exist; no work this repair turn.') from error
    schema=result_schema(role,protocol,comparison,formal_review=formal_review,review_enabled=review_enabled,
        final_only=final_only,final_delivery=final_delivery,auxiliary_fields=auxiliary_fields,
        final_decline=final_decline,delivery_review=delivery_review,delivery_rework_closed=delivery_rework_closed,
        delivery_resume_closed=delivery_resume_closed,delivery_correction=delivery_correction,
        worker_consultation_question=worker_consultation_question,advisory_assessment=advisory_assessment,
        worker_evidence_consultation=worker_evidence_consultation,worker_review_consultation=worker_review_consultation,worker_consultation_wait=worker_consultation_wait,
        optional_worker_summary=optional_worker_summary)
    if (isinstance(value,dict) and 'deliver' in schema['properties'].get('next_action',{}).get('enum',[])
            and (final_only and final_delivery or delivery_review is not None)
            and value.get('next_action')=='deliver' and (not isinstance(value.get('candidate_recommendation'),str)
                or not value['candidate_recommendation'].strip())):
        raise OutputRepairRequired('candidate_recommendation_missing',
            'FINAL delivery requires an explicit existing candidate_recommendation. Keep the same task and retained evidence; do not run new work.')
    try:
        jsonschema.Draft202012Validator(schema).validate(value)
    except jsonschema.ValidationError as error:
        location = '.'.join(map(str, error.absolute_path))[:128] or 'final response'
        if error.validator=='required':
            missing=[key for key in error.validator_value if key not in error.instance]
            detail='missing required field '+', '.join(missing)
        elif error.validator=='type':detail='expected '+str(error.validator_value)
        elif error.validator=='pattern' and location=='scientific_result':detail='expected nonblank scientific text'
        elif error.validator=='enum':detail='expected one of '+', '.join(map(str,error.validator_value))
        else:detail='must satisfy '+str(error.validator)
        raise OutputRepairRequired('invalid_fields', 'Correct '+location+': '+detail+'. Return corrected JSON; do not repeat experiments.') from error
    if role=='W' and optional_worker_summary and 'summary' not in value and not json_field_representable('scientific_result',value['scientific_result']):
        raise OutputRepairRequired('invalid_fields','Correct scientific_result: return UTF-8 scientific text for the missing summary excerpt. Preserve the original findings; do not repeat experiments.')
    if worker_consultation_question and role=='W' and value.get('stage_intent') in {'revise_h','review','extract'}:
        question=value.get('consultation_question')
        if not isinstance(question,str) or not question.strip():
            roles='H/A/E' if worker_review_consultation else 'H/E'
            raise OutputRepairRequired('consultation_question_missing',
                f'Correct consultation_question: give the concrete nonblank question for {roles} using retained candidates, originals and unresolved gaps; no new experiments.')
    return value


def envelope(job, payload):
    return {**payload, 'role': job['role'], 'direct_refs': job['direct_refs'],
            'next_action': 'formal_review_return' if job.get('formal_review') else payload.get('next_action', ''),
            'route_reason': job['instruction'] if job.get('formal_review') else payload.get('route_reason', '')}


def json_field_representable(key, value):
    """Test the existing strict UTF-8 JSON representation, including its key."""
    try:json.dumps({key:value},ensure_ascii=False,allow_nan=False).encode('utf-8')
    except (TypeError,ValueError,UnicodeError,OverflowError):return False
    return True


def scientific_projection(value, original):
    """Safe derived fields plus a locator; never rewrite the scientific original."""
    projected={};omitted=[]
    for index,(key,item) in enumerate(value.items()):
        if json_field_representable(key,item):projected[key]=item
        else:omitted.append(dict(field_index=index,code='unrepresentable_scientific_field'))
    if omitted:
        key='control_projection'
        while key in value:key+='_'+str(len(key))
        projected[key]=dict(kind='scientific_projection',original=original,
            diagnostics=omitted[:MAX_UNRESOLVED_LINKS],omitted_count=max(0,len(omitted)-MAX_UNRESOLVED_LINKS))
    return projected


def first_sentence(text, limit=240):
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    match = re.search(r'(?<=[.!?])\s|(?<=[。！？])|\n', text)
    sentence = text[:match.start()].strip() if match else text
    return sentence if limit is None or len(sentence) <= limit else sentence[:limit - 1].rstrip() + '…'


def result_summary(payload):
    """Preserve an authored summary, or quote the first sentence for a derived view."""
    if 'summary' in payload:
        return payload['summary']
    return first_sentence(payload.get('scientific_result'), limit=None) or ''


def result_projection(job, payload):
    return scientific_projection(envelope(job,payload),'node:%03d/scientific-output' % job['step'])


def _whole_limitations(values, *, byte_limit=1024):
    """Keep whole authored entries; a long item cannot crowd out later caveats."""
    selected=[]
    for value in values:
        if len((json.dumps([*selected,value],ensure_ascii=False,indent=2)+'\n').encode())<=byte_limit:
            selected.append(value)
    return selected,len(values)-len(selected)


def _parent_view(job, ref, *, source=None, limitation_bytes=1024):
    directory = str(Path(ref['path']).parent / 'artifacts')
    entries = [row for row in job.get('direct_entry_points', [])
               if row['path'].startswith(directory + '/')]
    view = dict(conclusion=ref['path'], artifacts=directory)
    if entries:
        view['evidence'] = entries[:16]
        if len(entries) > 16:
            view['evidence_omitted_count'] = len(entries) - 16
    if source is not None:
        if ref not in job.get('direct_refs',[]):raise ValueError('Parent view has no exact task binding')
        payload=source['public']
        view['role']=source['facts']['job']['role']
        fields=()
        if view['role']=='W' and job['role']=='A':
            fields=(('summary',384),('scientific_result',1536))
        elif (view['role']=='W' and job['role'] in {'H','E'} and job.get('purpose')=='worker_consultation'
                and ref['path']==f'inputs/parents/{(job.get("evidence_return") or {}).get("step",0):03d}/conclusion.json'):
            # The requester's own conclusion frames the exact consultation question.
            fields=(('scientific_result',1536),)
        elif (view['role']=='A' and job['role']=='A' and delivery_review.scope(job)=='delivery_review'):
            # A final reassessment carries the prior final A request and result.
            fields=(('scientific_result',1536),)
            view['next_action']=payload.get('next_action')
            if payload.get('decision_request') is not None:
                view['decision_request']=copy.deepcopy(payload['decision_request'])
        elif job['role']=='W' and view['role'] in {'H','A','E'}:
            advice_step=(job.get('worker_continuation') or {}).get('advice_step')
            delivery_advice=False
            from . import continuation
            latest_parent=continuation.direct_parent_step(job)
            if (view['role']=='A'
                    and ref['path']==f'inputs/parents/{latest_parent:03d}/conclusion.json'):
                prior=delivery_review.binding(source['facts']['job'])
                current=delivery_review.binding(job)
                action=payload.get('next_action')
                ordinary=not any(job.get(key) for key in ('purpose','formal_review','final_only',
                    'final_report','engineering_repair','author_correction','correction_request'))
                delivery_advice=(prior is not None and prior['kind']=='delivery_review' and ordinary
                    and (action=='resume_research' and job.get('evidence_return') is None
                        or action=='continue_w' and prior['corrections_used']==0 and current is not None
                            and current['kind']=='delivery_correction' and current['step']==latest_parent))
            if (delivery_advice or type(advice_step) is int
                    and ref['path']==f'inputs/parents/{advice_step:03d}/conclusion.json'):
                view['relation']='consultation_advice'
                capacity=3072 if delivery_advice else 1536
                fields=(('scientific_result',capacity),)
                if not isinstance(payload.get('scientific_result'),str) or not payload['scientific_result'].strip():
                    fields=(('summary',capacity),)
                if delivery_advice:
                    view['next_action']=payload['next_action']
                    view['decision_request']=copy.deepcopy(payload['decision_request'])
                    if job.get('delivery_context') is not None:
                        view['correction_subject']=copy.deepcopy(job['delivery_context']['subject'])
            elif advice_step is None and delivery_review.scope(job) is None:
                # An assigned H/A/E return reaches W with its authored result.
                # A bound advice relation above is the only advice text shown once.
                fields=(('scientific_result',1536),)
        for key,capacity in fields:
            text=payload.get(key)
            if isinstance(text,str):
                view[key]=text.encode()[:capacity].decode('utf-8',errors='ignore')
                if view[key]!=text:view[key+'_truncated']=True
        view['limitations'],view['limitations_omitted_count']=_whole_limitations(payload['limitations'],byte_limit=limitation_bytes)
        member=source['member']
        view['history_alias']='inputs/history/'+str(Path(member['navigation']['path']).parent/'science.json')
    return view


def _load_parent_source(root, step, *, base, head, sources, members, prefix, resolve_choices=False):
    from . import handoff_state, accepted_prefix
    if step not in sources:
        sources[step]=handoff_state.source_facts(root,step,base=base,head=head,resolve_choices=resolve_choices)
    elif 'payload' not in sources[step] or resolve_choices and 'control' not in sources[step]:
        handoff_state.source_facts_from_sealed(root,sources[step],head=head,resolve_choices=resolve_choices)
    if step not in members:
        members[step]=accepted_prefix.member(root,prefix,step)
    if members[step]['seal_ref'] != sources[step]['seal_ref']:
        raise ValueError('Assessment source is outside its exact frozen history')
    return sources[step]


def _parent_public(job, ref, *, source):
    from . import candidate_refs
    reported=candidate_refs.public_science_fields(source['payload'],candidate_refs.for_job(job))
    return reported, scientific_projection(reported,str(Path(ref['path']).parent/'scientific-original.json'))


def _active_inputs(root, work, *, preparing_author=False):
    if sys.platform == 'darwin':
        from . import mac_input_view
        return mac_input_view.input_display_check(root, work, preparing_author=preparing_author)
    return None


def _check_display(registration, work, row, original, *, sources=None):
    target = work / row['path']
    if registration is not None:
        registration(row, original, sources=sources)
    elif os.path.lexists(target) and regular(target).stat().st_size != row['size_bytes']:
        raise ValueError('The material actually read by this role changed')


def _accept_parent_public(root, job, ref, *, source, registration):
    """Accept the selected public file once, using the already parsed original."""
    _, public=_parent_public(job,ref,source=source)
    work=workspace(root,job['step'])
    target=work/ref['path']
    if registration is not None:
        projected = public != source['payload']
        original = target if projected else source['raw_path']
        registration(ref, original, parent=True)
        if original.stat().st_size != ref['size_bytes']:
            raise ValueError('Direct scientific original changed')
        if projected and regular(original).read_bytes() != json_bytes(public):
            raise ValueError('Scientific parent view differs from its verified original')
    elif os.path.lexists(target):
        path=regular(target)
        if path.stat().st_size != ref['size_bytes']:
            raise ValueError('Direct scientific original changed')
        if read_scientific_output(path) != public:
            raise ValueError('Scientific parent view differs from its verified original')
    elif public != source['payload']:
        raise ValueError('Bound public parent projection is unavailable')
    elif ref['size_bytes'] != source['seal']['raw_ref']['size_bytes']:
        raise ValueError('Direct scientific original changed')
    return public


def managed_material_path(job, call_id, name):
    prefix=f'inputs/parents/{job["step"]:03d}/'
    if job.get('managed_output_view')==1:
        return f'{prefix}experiments/{call_id}/outputs/{name}'
    return f'{prefix}artifacts/experiments/{call_id}/artifacts/{name}'


def material_name(work, row):
    """Use the producer's declared scientific name, independent of storage."""
    step = int(work.name)
    prefix = f'inputs/parents/{step:03d}/artifacts/'
    parts=PurePosixPath(row['path']).parts
    if (len(parts)>=7 and parts[:4]==('inputs','parents',f'{step:03d}','experiments')
            and parts[5]=='outputs'):
        local=f'experiments/{parts[4]}/artifacts/'+'/'.join(parts[6:])
    elif row['path'].startswith(prefix):
        local=row['path'][len(prefix):]
    else:
        raise ValueError('Scientific entry point has no exact producer output binding')
    normalized = PurePosixPath(local)
    if (not normalized.parts or normalized.is_absolute() or '..' in normalized.parts
            or '\\' in local or normalized.as_posix() != local):
        raise ValueError('Scientific entry point has no canonical public output path')
    return local if local.startswith('experiments/') else 'artifacts/'+local


def artifact_entry_points(work, payload, materials, protocol=CURRENT, unresolved=None):
    """Resolve explicit inline scientific links, never infer paths from prose."""
    from .protocol import _current
    _current(protocol, 'Scientific artifact links')
    targets={}
    for row in materials:
        local=material_name(work,row)
        names=(local,'artifacts/'+local) if local.startswith('experiments/') else (local,)
        for name in names:
            if name in targets and targets[name]!=row['path']:
                raise ValueError('Scientific entry point is ambiguous')
            targets[name]=row['path']
    entries, seen = [], set()
    def unavailable(label, target, reason):
        if unresolved is not None:
            if len(unresolved['items']) < MAX_UNRESOLVED_LINKS:
                clip = lambda value, capacity: value.encode()[:capacity].decode('utf-8', errors='ignore')
                unresolved['items'].append(dict(label=clip(label, 160), target=clip(target, 512), reason=reason))
            else:
                unresolved['omitted_count'] += 1
    links = re.finditer(r'\[([^\]\n]+)\]\((?:<([^>\n]+)>|([^\s()]+))\)', payload['scientific_result'])
    for link in links:
        label, angled, plain = link.groups()
        target = angled if angled is not None else plain
        try:
            url = urlsplit(target)
        except ValueError:
            unavailable(label, target, 'malformed_scientific_link')
            continue
        if url.scheme or url.netloc:
            continue
        decoded = unquote(url.path)
        normalized = PurePosixPath(decoded)
        if not normalized.parts or normalized.parts[0] not in {'artifacts', 'experiments'}:
            if (normalized.is_absolute() or '..' in normalized.parts
                    or '\\' in decoded or decoded.startswith('.') or url.fragment == REUSE_FRAGMENT):
                unavailable(label, target, 'unmanaged_or_legacy_link')
            continue
        if '..' in normalized.parts or url.query or '\\' in decoded:
            unavailable(label, target, 'Scientific artifact links require an exact local deliverable path')
            continue
        path = normalized.as_posix()
        if path not in targets:
            unavailable(label, target, 'Scientific artifact link does not name a selected deliverable')
            continue
        if targets[path] not in seen:
            entries.append(dict(label=label[:160], path=targets[path]))
            seen.add(targets[path])
    return entries


def _public_materials(materials):
    """Project descriptors whose exact membership was accepted by their owner."""
    return [{key:value for key,value in material.items() if key!='file_stat'} for material in materials]


def _accept_selected_inputs(work, payload, job, diagnostics=None, *, _policy=None, _sources=None):
    """Resolve explicit reuse intent against this role's already frozen inputs."""
    from .protocol import require_job_format
    require_job_format(job)
    root = work.parents[2]
    bound = {row['path']: row for row in job['direct_materials']}
    selected, seen = [], set()
    sources = {} if _sources is None else _sources
    choices = []
    choice = None if job.get('purpose')=='worker_consultation' or guidance.advisory_assessment(job) else payload.get('implementation_selection')
    if choice is not None and (not isinstance(choice,list) or any(not isinstance(item,str) for item in choice)
            or not json_field_representable('implementation_selection',choice)):
        if diagnostics is not None:diagnostics.append(dict(code='implementation_unresolved',subject='unparseable explicit selection'))
        return []  # Invalid explicit choice never inherits or partly applies.
    if choice is None:
        if job.get('input_selection_status') == 'unresolved':
            if diagnostics is not None:
                diagnostics.append(dict(code='implementation_unresolved', subject='inherited unresolved choice'))
            return []
        return job.get('selected_inputs', [])
    else:
        from . import history
        unresolved = []
        for object_id in dict.fromkeys(choice):
            try:
                from . import candidate_refs
                canonical=candidate_refs.resolve_reference(root,job,object_id)
                if candidate_refs.is_available(root,job,canonical):
                    matches=[item['material'] for item in history.candidate_materials(root,job,candidate_id=canonical)]
                    if len(matches)!=1:raise history.UnresolvedImplementation('Candidate has no unique exact implementation')
                    row=matches[0]
                else:row = history.resolve_implementation(root, object_id, job['history']['prefix'])
            except ValueError as error:
                if not isinstance(error,(history.UnresolvedImplementation,candidate_refs.UnresolvedCandidateReference)) and str(error) not in {
                        'Candidate reference is outside this frozen scientific task','Use the listed scientific candidate reference'}:
                    raise
                unresolved.append(dict(code='implementation_unresolved', subject=object_id))
                continue
            choices.append((object_id, row))
        if unresolved:
            if diagnostics is not None:
                diagnostics.extend(unresolved)
            return []  # No partial selection or fallback to a former choice.
    material_seen = set()
    for label, row in choices:
        if row['path'] in material_seen:
            continue
        material_seen.add(row['path'])
        source = Path(row['source'])
        # The sealed public path identifies the producer even when a managed
        # output's retained bytes live in this instance's original archive.
        from . import originals
        managed = originals.managed_material_parts(row['path'])
        match = re.fullmatch(r'inputs/parents/([0-9]{3,})/artifacts/(.+)', row['path'])
        normalized = PurePosixPath(row['path'])
        if ((match is None and managed is None) or '..' in normalized.parts or '\\' in row['path']
                or normalized.as_posix() != row['path']):
            raise ValueError('Implementation reuse requires an original instance node')
        origin = match[1] if match is not None else f'{managed[0]:03d}'
        origin_step = int(origin)
        if origin != f'{origin_step:03d}' or not 0 < origin_step < job['step']:
            raise ValueError('Implementation reuse requires an exact preceding node')
        from . import handoff_state
        if origin_step not in sources:
            owner = originals.node(root, origin_step)
            sources[origin_step] = handoff_state.sealed_facts(root, origin_step, owner=owner)
        facts = sources[origin_step]
        identity = facts['seal']
        originals.bound_material_path(root, row, source=facts['owner'], seal=identity)
        if source.resolve() != source.absolute():
            raise ValueError('Selected original implementation changed or is not sealed')
        selected.append(dict(label=label[:160], origin_step=origin_step,
            origin_result_ref=identity['result_ref'], material=row))
    from . import material_references
    return material_references.bind_selected(selected, sources=sources)


def selected_inputs(inventory):
    """Read the current owner's accepted selection; never inspect materials."""
    return inventory.selected_inputs


def _relayed_materials(job, payload, selected):
    """Keep current inputs through direction, assessment and exact E returns."""
    requester = job.get('evidence_return')
    extraction_return = (job['role'] == 'E' and isinstance(requester, dict)
        and requester.get('role') in {'A', 'H', 'W'} and type(requester.get('step')) is int
        and 0 < requester['step'] < job['step']
        and any(ref['path'] == f'inputs/parents/{requester["step"]:03d}/conclusion.json'
            for ref in job['direct_refs']))
    if ((job['role'] not in {'A','H','W'} and not extraction_return) or job.get('purpose') not in {None,'worker_consultation'}
            or any(job.get(key) for key in ('final_report', 'final_only', 'formal_review',
                'author_correction', 'correction_request'))):
        return None
    if job.get('purpose')=='worker_consultation' or guidance.advisory_assessment(job) or payload.get('implementation_selection') is None:
        return [] if job.get('input_selection_status') == 'unresolved' else job['material_refs']
    groups = []
    for row in selected:
        ref = row['material_ref']
        group = next((item for item in groups if item['list_ref'] == ref['list_ref']), None)
        if group is None:
            group = dict(list_ref=ref['list_ref'], ids=[])
            groups.append(group)
        if ref['id'] not in group['ids']:
            group['ids'].append(ref['id'])
    return groups


def _material_options(materials, *, sources):
    """Expose current originals under their producer's unchanged object IDs."""
    indexes, options = {}, []
    for material in materials:
        step = int(PurePosixPath(material['path']).parts[2])
        if step not in indexes:
            facts = sources[step]
            indexes[step] = {row['path']: (index, row) for index, row in enumerate(
                sorted(_public_materials(facts['seal']['materials']), key=lambda row: row['path']), 1)}
        index, original = indexes[step][material['path']]
        if original != material:
            raise ValueError('Implementation option differs from its exact producer')
        options.append(dict(id=f'{sources[step]["job"]["role"]}{step:03d}-I{index:03d}',
            label=Path(material['path']).name.encode()[:160].decode('utf-8', errors='ignore'),
            path=material['path']))
    return options


MAX_PRIOR_ASSESSMENTS = 6
MAX_PRIOR_ASSESSMENTS_BYTES = 2048
MAX_DELIVERY_REVIEW_HOPS = 32


def _assessment_return_requester(worker, prior):
    """Recognize one exact consultation/advisory return from its direct links."""
    requester = prior['step'] - 1
    special = ('formal_review', 'final_only', 'final_report',
        'engineering_repair', 'author_correction', 'correction_request')
    if (requester <= 0 or prior.get('fork_source') is not None or any(prior.get(key) for key in special)
            or not all(any(ref.get('path') == f'inputs/parents/{requester:03d}/conclusion.json'
                for ref in task.get('direct_refs', [])) for task in (worker, prior))):
        return None
    if (prior.get('purpose') == 'worker_consultation' and prior.get('role') in {'H', 'A', 'E'}
            and prior.get('evidence_return') == dict(role='W', step=requester)):
        return requester
    if (prior.get('role') == 'A' and prior.get('purpose') is None
            and delivery_review.scope(prior) is None):
        return requester
    return None


def _prior_delivery_review(worker, *, sources, members, seen, traversal=None, hop_limit=16):
    """Follow one frozen direct W return back to its preceding delivery-review A."""
    from . import continuation
    def source(step):
        facts = sources[step]
        if members[step]['seal_ref'] != facts['seal_ref']:
            raise ValueError('Assessment source is outside its exact frozen history')
        return facts

    hops = 0
    while worker['role'] == 'W':
        if (worker['step'] in seen or worker.get('fork_source') is not None
                or any(worker.get(key) for key in (
                'purpose', 'formal_review', 'final_only', 'final_report',
                'engineering_repair', 'author_correction', 'correction_request'))):
            return None
        previous = continuation.direct_parent_step(worker)
        if not 0 < previous < worker['step'] or not any(ref['path'] == f'inputs/parents/{previous:03d}/conclusion.json'
                for ref in worker.get('direct_refs', [])):
            return None
        if hops >= hop_limit:
            if traversal is not None:
                traversal['truncated'] = True
            return None
        seen.add(worker['step'])
        hops += 1
        facts = source(previous)
        prior = facts['job']
        if (prior.get('fork_source') is not None or any(prior.get(key) for key in (
                'formal_review', 'final_only', 'final_report', 'engineering_repair',
                'author_correction', 'correction_request'))):
            return None
        if prior['role'] == 'W':
            worker = prior
            continue
        bound = delivery_review.binding(prior)
        if prior['role'] != 'A' or bound is None or bound['kind'] != 'delivery_review':
            requester = _assessment_return_requester(worker, prior)
            if requester is not None:
                worker = source(requester)['job']
                if traversal is not None:
                    traversal['consultation_return'] = True
                continue
            return None
        if 'payload' not in facts:
            raise KeyError(previous)
        science = facts['payload']
        action = science.get('next_action')
        correction = delivery_review.binding(worker)
        if (action == 'resume_research' and worker.get('evidence_return') is not None
                or action == 'continue_w' and (bound['corrections_used'] != 0
                    or correction != delivery_review.make('delivery_correction', previous, 1))
                or action not in {'resume_research', 'continue_w'}):
            return None
        reviewed = source(bound['step'])
        if 'payload' not in reviewed:
            raise KeyError(bound['step'])
        delivery_review.validate_parent(prior, sources)
        if reviewed['job']['role'] != 'W':
            return None  # No implicit candidate author through an A decision.
        if not any(ref['path'] == f'inputs/parents/{bound["step"]:03d}/conclusion.json'
                for ref in worker.get('direct_refs', [])):
            return None
        return previous, prior, science, action, reviewed
    return None


def _prior_assessment_entry(step, prior, science, action, *, members):
    directory = str(Path(members[step]['navigation']['path']).parent)
    entry = dict(step=step, original='inputs/history/' + directory + '/science.json', next_action=action)
    request = scientific_field(prior, science, 'decision_request')
    if request is not None:
        entry['decision'] = request['decision']
        question = request['question']
        excerpt = question.encode()[:240].decode('utf-8', errors='ignore')
        entry['question'] = excerpt
        if excerpt != question:
            entry['question_truncated'] = True
    summary = result_summary(science)
    if summary:
        excerpt = summary.encode()[:240].decode('utf-8', errors='ignore')
        entry['summary'] = excerpt
        if excerpt != summary:
            entry['summary_truncated'] = True
    return entry


def _assessment_reassessment(job, current, *, sources, members):
    """Follow frozen direct W returns; feedback never depends on candidate matching."""
    if delivery_review.scope(job) != 'delivery_review' or current['role'] != 'W':
        return None

    def source(step):
        facts = sources[step]
        if members[step]['seal_ref'] != facts['seal_ref']:
            raise ValueError('Assessment source is outside its exact frozen history')
        return facts

    seen = set()
    traversal = {}
    found = _prior_delivery_review(current, sources=sources, members=members, seen=seen,
        traversal=traversal, hop_limit=MAX_DELIVERY_REVIEW_HOPS)
    if found is None:
        return None
    previous, prior, science, action, reviewed = found
    directory = str(Path(members[previous]['navigation']['path']).parent)
    original = 'inputs/history/' + directory + '/science.json'
    result = dict(previous_a=dict(step=previous, original=original, next_action=action),
        interpretation='Prior A findings remain open questions. Current W repair claims are authored claims, not independent assessment proof.')
    request = scientific_field(prior, science, 'decision_request')
    if request is not None:
        result['previous_a']['decision_request'] = dict(decision=request['decision'])
        for key, capacity in (('question', 512), ('change_criterion', 768)):
            text = request[key]
            excerpt = text.encode()[:capacity].decode('utf-8', errors='ignore')
            result['previous_a']['decision_request'][key] = excerpt
            if excerpt != text:
                result['previous_a']['decision_request'][key + '_truncated'] = True
    text = science.get('scientific_result')
    if isinstance(text, str):
        excerpt = text.encode()[:768].decode('utf-8', errors='ignore')
        result['previous_a']['scientific_result'] = excerpt
        if excerpt != text:
            result['previous_a']['scientific_result_truncated'] = True
    limitations, omitted = _whole_limitations(science.get('limitations', []), byte_limit=512)
    result['previous_a'].update(limitations=limitations, limitations_omitted_count=omitted)
    returned = source(current['step'])
    if 'payload' not in returned:
        raise KeyError(current['step'])
    if traversal.get('consultation_return'):
        result['comparison'] = dict(status='unknown',
            reason='Intervening consultation or advisory return does not establish candidate correspondence.',
            current_candidates=(job.get('history', {}).get('view', {}).get('indexes', {})).get('candidates'))
        changes = None
    else:
        result['comparison'] = _assessment_comparison(job, reviewed, returned)
        changes = _assessment_authored_changes(reviewed, returned, members=members)
    if changes is not None:
        result['authored_changes'] = changes
    earlier = []
    cursor = reviewed['job']
    traversal = {}
    while True:
        # At the assessment cap, inspect only the cursor's known terminal
        # conditions; do not acquire another original just to count it.
        step_found = _prior_delivery_review(cursor, sources=sources, members=members, seen=seen,
            traversal=traversal, hop_limit=0 if len(earlier) == 32 else 16)
        if step_found is None:
            break
        e_step, e_prior, e_science, e_action, e_reviewed = step_found
        earlier.append(_prior_assessment_entry(e_step, e_prior, e_science, e_action, members=members))
        cursor = e_reviewed['job']
    if earlier or traversal.get('truncated'):
        selected = []
        for entry in earlier:
            candidate = [*selected, entry]
            if len(candidate) <= MAX_PRIOR_ASSESSMENTS and len(json.dumps(candidate, ensure_ascii=False).encode()) <= MAX_PRIOR_ASSESSMENTS_BYTES:
                selected = candidate
            else:
                break
        result['prior_assessments'] = selected
        result['prior_assessments_omitted_count'] = len(earlier) - len(selected)
        if traversal.get('truncated'):
            result['prior_assessments_omitted_count_is_lower_bound'] = True
    return result


def _assessment_authored_changes(before, after, *, members):
    """Compare accepted authored file slots without reopening scientific originals."""
    excluded = {'history', 'retained', 'retained-experiments', 'experiments', 'execution-logs', 'logs',
        'control', 'control-ledger', 'native-evidence', 'host-history', '__pycache__', '.git'}

    def authored(facts):
        prefix = f'inputs/parents/{facts["job"]["step"]:03d}/artifacts/'
        grouped = {}
        for row in facts['seal'].get('materials', []):
            path = row.get('path')
            if not isinstance(path, str) or not path.startswith(prefix):
                continue  # Relayed or historical producers are not this W's authored slot.
            relative = path[len(prefix):]
            parts = relative.split('/')
            if (not relative or PurePosixPath(relative).as_posix() != relative
                    or any(not part or part in {'.', '..'} for part in parts)
                    or parts[0].lower() in excluded
                    or '\\' in relative or any(ord(char) < 32 or ord(char) == 127 for char in relative)
                    or PurePosixPath(relative).suffix.lower() in {'.log', '.pyc'}
                    or parts[-1].lower() in {'stdout', 'stderr', 'stdout.txt', 'stderr.txt'}
                    or type(row.get('size_bytes')) is not int or row['size_bytes'] < 0):
                continue
            grouped.setdefault(relative, []).append(row)
        return {path: rows[0] for path, rows in grouped.items() if len(rows) == 1}

    old, new = authored(before), authored(after)
    changes = []
    shared = sorted(old.keys() & new.keys())
    for path in shared:
        previous, current = old[path], new[path]
        if previous['size_bytes'] != current['size_bytes']:
            changes.append(dict(path='artifacts/' + path, basis='different_sealed_sizes',
                previous_size_bytes=previous['size_bytes'], current_size_bytes=current['size_bytes']))
    if not changes:
        return None
    view = dict(previous_w=dict(step=before['job']['step'],
            index='inputs/history/' + members[before['job']['step']]['navigation']['path']),
        current_w=dict(step=after['job']['step'],
            index='inputs/history/' + members[after['job']['step']]['navigation']['path']),
        interpretation='Comparable authored file paths only; changed bytes do not establish candidate identity or scientific improvement.',
        files=[], omitted_count=len(changes))
    for row in changes:
        candidate = dict(view, files=[*view['files'], row], omitted_count=view['omitted_count'] - 1)
        if len(view['files']) < 3 and len(json.dumps(candidate, ensure_ascii=False).encode()) <= 1536:
            view = candidate
    return view if view['files'] else None


def _assessment_comparison(job, before, after):
    """Compare uniquely nominated entities using accepted observations only."""
    from . import candidate_refs
    result = dict(status='unknown', reason='No unique verifiable candidate correspondence.',
        current_candidates=(job.get('history', {}).get('view', {}).get('indexes', {})).get('candidates'))

    def nominations(facts):
        declared = facts['payload'].get('candidate_nominations')
        if not isinstance(declared, dict) or not declared.get('representatives'):
            return {}
        if 'control' not in facts:
            raise KeyError(('assessment_control', facts['job']['step']))
        rows = facts['control'][1].get('candidate_nominations', {}).get('representatives', [])
        grouped = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get('mechanism_ref'), str):
                grouped.setdefault(row['mechanism_ref'], []).append(row.get('candidate'))
        return {key: values[0] for key, values in grouped.items()
            if len(values) == 1 and isinstance(values[0], str)}

    old, new = nominations(before), nominations(after)
    shared = sorted(old.keys() & new.keys())
    if not shared:
        return result

    def observations(facts):
        step = facts['job']['step']
        if 'assessment_observation' not in facts:
            raise KeyError(('assessment_observation', step))
        observed = facts['assessment_observation'] or {}
        try:
            mapping = candidate_refs.references([dict(step=step, role='W', observation=observed)])
        except ValueError:
            mapping = {}  # Ambiguous optional comparison stays unknown.
        return observed, mapping

    old_observation, old_refs = observations(before)
    new_observation, new_refs = observations(after)
    old_rows = old_observation.get('candidates', [])
    new_rows = new_observation.get('candidates', [])
    comparisons = []
    for mechanism in shared:
        candidates = [[row for row in rows if row['id'] == identity]
            for rows, identity in ((old_rows, old[mechanism]), (new_rows, new[mechanism]))]
        if any(len(rows) != 1 for rows in candidates):
            continue
        previous, current = candidates[0][0], candidates[1][0]
        if previous['id'] not in old_refs or current['id'] not in new_refs:
            continue
        relations = [context for context in new_observation.get('contexts', [])
            if context.get('candidate_id') == current['id']
                and (context.get('parent') or {}).get('status') == 'declared'
                and (context.get('parent') or {}).get('candidate_id') == previous['id']
                and (context.get('parent') or {}).get('source') == 'sealed'
                and context.get('status') == 'known_success']
        if previous['id'] != current['id'] and len(relations) != 1:
            continue  # Shared mechanism or filename alone never establishes correspondence.
        row = dict(mechanism_ref=mechanism, previous_candidate=old_refs[previous['id']],
            current_candidate=new_refs[current['id']], metrics_status='unknown', artifact_status='unknown')
        if (previous.get('evaluation_key') is not None
                and previous.get('evaluation_key') == current.get('evaluation_key')
                and previous.get('direction') == current.get('direction')
                and type(previous.get('metric')) in (int, float)
                and type(current.get('metric')) in (int, float)):
            row['metrics_status'] = 'available'
            if previous['metric'] != current['metric']:
                row['changed_metric'] = dict(evaluation_key=previous['evaluation_key'],
                    direction=current.get('direction'), previous=previous['metric'], current=current['metric'])
        # The unique nominated candidate artifact is a typed entity slot. Different
        # byte sizes prove changed bytes; equal sizes cannot establish equality.
        artifacts = [[item for item in candidate.get('evidence', [])
            if isinstance(item, dict) and isinstance(item.get('name'), str)
                and type(item.get('size_bytes')) is int]
            for candidate in (previous, current)]
        if all(len(items) == 1 for items in artifacts):
            prior_artifact, current_artifact = artifacts[0][0], artifacts[1][0]
            if prior_artifact['size_bytes'] != current_artifact['size_bytes']:
                row['artifact_status'] = 'changed'
                row['changed_artifact'] = dict(previous_candidate=row['previous_candidate'],
                    current_candidate=row['current_candidate'],
                    previous_size_bytes=prior_artifact['size_bytes'],
                    current_size_bytes=current_artifact['size_bytes'])
        comparisons.append(row)
    selected = []
    for row in comparisons:
        if (len(selected) < 2 and len(json.dumps([*selected, row], ensure_ascii=False).encode()) <= 2048):
            selected.append(row)
    if selected:
        result.update(status='available', reason='Matched representative nominations by accepted candidate identity or declared parent.',
            candidates=selected, omitted_count=len(comparisons)-len(selected))
    elif comparisons:
        result.update(reason='Comparison exceeds the bounded summary; read exact indexed originals.',
            omitted_count=len(comparisons))
    return result


def _assessment_handoff(job, *, sources, members, policy):
    """Locate the prior decision through the exact W/H route, never recency."""
    if (job['role'] != 'A' or job.get('purpose') is not None or job.get('final_report')
            or job.get('final_only') or job.get('formal_review') or job.get('fork_source')
            or job.get('author_correction') or job.get('correction_request')):
        return None
    def source(step):
        facts = sources[step]
        if members[step]['seal_ref'] != facts['seal_ref']:
            raise ValueError('Assessment source is outside its exact frozen history')
        return facts['job']

    def payload(step):
        if 'payload' not in sources[step]:
            raise KeyError(step)
        return sources[step]['payload']

    parents = [(ref, source(int(Path(ref['path']).parts[2]))) for ref in job['direct_refs']]
    current = next((parent for _, parent in parents if parent['step'] == job['step'] - 1), None)
    if (current is None or current.get('engineering_repair')
            or current.get('author_correction') or current.get('correction_request')):
        return None
    reassessment = _assessment_reassessment(job, current, sources=sources, members=members)
    if reassessment is not None:
        return dict(current_w=f'inputs/parents/{current["step"]:03d}/conclusion.json',
            reassessment=reassessment)
    view = {}
    for role in ('W', 'H'):
        refs = [ref['path'] for ref, parent in parents if parent['role'] == role]
        if len(refs) > 1:
            return None  # No implicit choice between scientific scopes.
        if refs:
            view['current_' + role.lower()] = refs[0]
    context = current.get('decision_context')
    previous_a = None
    relation = 'context_only'
    if current['role'] == 'E':
        requester = current.get('evidence_return') or {}
        if requester.get('role') == 'A':
            previous_a = next((parent for _, parent in parents if parent['step'] == requester.get('step')), None)
            if previous_a is not None:
                science = payload(previous_a['step'])
                if (science.get('next_action') != 'extract' or job['instruction'] != science.get('route_reason')
                        or not any(ref['path'] == f'inputs/parents/{previous_a["step"]:03d}/conclusion.json'
                                   for ref in current['direct_refs'])):
                    previous_a = None
    elif current['role'] == 'A':
        science = payload(current['step'])
        if science.get('next_action') == 'audit' and job['instruction'] == science.get('route_reason'):
            previous_a = current
    elif current['role'] not in {'W', 'H'}:
        return None
    if current['role'] in {'A', 'E'} and previous_a is None:
        return None
    if context is None and current['role'] == 'W':
        predecessor = current['step'] - 1
        if any(ref['path'] == f'inputs/parents/{predecessor:03d}/conclusion.json'
               for ref in current['direct_refs']):
            parent = source(predecessor)
            if parent['role'] == 'H':
                science = payload(predecessor)
                if science.get('next_action') == 'experiment' and current['instruction'] == science.get('route_reason'):
                    context = parent.get('decision_context')
    if context is not None:
        step = int(Path(context['source_original']).parts[2])
        previous_a = source(step)
        relation = 'scope_revision_context' if context['source_action'] == 'revise_h' else 'context_only'
    if previous_a is not None:
        prior = previous_a
        step = prior['step']
        if (prior['role'] == 'A' and not prior.get('purpose') and not prior.get('formal_review')
                and not prior.get('author_correction') and not prior.get('correction_request')):
            seal = sources[step]['seal']
            view['previous_a'] = dict(step=step,
                original=f'inputs/context/{step:03d}/scientific-original.json',
                relation=relation, materials=[row['path'] for row in seal['materials']])
            view['previous_a']['implementations']='inputs/history/'+members[step]['navigation']['path']
    return view


def _load_assessment_handoff(root, job, *, base, head, sources, members, policy):
    """Load only a source explicitly reached by this task's existing route."""
    from . import accepted_prefix, handoff_state
    while True:
        try:
            return _assessment_handoff(job,sources=sources,members=members,policy=policy)
        except KeyError as error:
            step=error.args[0]
            if (isinstance(step, tuple) and len(step) == 2
                    and step[0] in {'assessment_control', 'assessment_observation'}):
                kind, step = step
                if type(step) is not int or not 0 < step < job['step'] or step not in sources:
                    raise
                if kind == 'assessment_control':
                    if 'control' in sources[step]:raise
                    handoff_state.source_facts_from_sealed(root, sources[step], head=head, resolve_choices=True)
                else:
                    if 'assessment_observation' in sources[step]:raise
                    sources[step]['assessment_observation'] = handoff_state.observation_from_facts(
                        root, sources[step], head=head)
                continue
            if type(step) is not int or not 0 < step < job['step']:
                raise
            if step not in sources:
                sources[step]=handoff_state.sealed_facts(root,step,base=base)
            elif step in members:
                if 'payload' in sources[step]:
                    raise
                handoff_state.source_facts_from_sealed(root,sources[step],head=head,resolve_choices=False)
            if step not in members:
                members[step]=accepted_prefix.member(root,accepted_prefix.for_job(job),step)


def _delivery_review_phase(job, *, sources, members, hop_limit=MAX_DELIVERY_REVIEW_HOPS):
    """Classify a delivery_review job from sealed direct lineage without guessing."""
    if delivery_review.scope(job) != 'delivery_review':
        return None
    if job.get('fork_source') is not None:
        return 'unknown'
    handoff = job.get('assessment_handoff') or {}
    bound = delivery_review.binding(job)
    if handoff.get('reassessment') or bound['corrections_used'] == 1:
        return 'reassessment'
    from . import continuation

    def source(step):
        facts = sources[step]
        if members[step]['seal_ref'] != facts['seal_ref']:
            raise ValueError('Assessment source is outside its exact frozen history')
        return facts['job']

    def links(task, step):
        return any(ref.get('path') == f'inputs/parents/{step:03d}/conclusion.json'
            for ref in task.get('direct_refs', []))

    special = ('formal_review', 'final_only', 'final_report',
        'engineering_repair', 'author_correction', 'correction_request')
    worker_step = bound['step']
    if not links(job, worker_step):
        return 'unknown'
    worker = source(worker_step)
    if worker.get('role') != 'W':
        return 'unknown'

    seen = set()
    hops = 0
    while worker.get('role') == 'W':
        step = worker['step']
        if step in seen or worker.get('fork_source') is not None or any(worker.get(k) for k in ('purpose', *special)):
            return 'unknown'
        if step == 1:
            return 'initial'
        previous = continuation.direct_parent_step(worker)
        if not 0 < previous < step or not links(worker, previous) or hops >= hop_limit:
            return 'unknown'
        seen.add(step)
        hops += 1
        prior = source(previous)
        if prior.get('fork_source') is not None or any(prior.get(k) for k in special):
            return 'unknown'
        if prior.get('role') == 'W':
            worker = prior
            continue
        if prior.get('role') == 'A' and delivery_review.scope(prior) == 'delivery_review':
            return 'reassessment'
        if prior.get('role') == 'H' and prior.get('purpose') is None and previous == 1:
            return 'initial'
        requester = _assessment_return_requester(worker, prior)
        if requester is not None:
            worker = source(requester)
            continue
        return 'unknown'
    return 'unknown'


def _load_delivery_review_phase(root, job, *, base, sources, members):
    """Acquire only sealed jobs on the direct lineage needed to resolve review phase."""
    if delivery_review.scope(job) != 'delivery_review':
        return None
    from . import accepted_prefix, handoff_state
    while True:
        try:
            return _delivery_review_phase(job, sources=sources, members=members)
        except KeyError as error:
            step = error.args[0]
            if type(step) is not int or not 0 < step < job['step']:
                raise
            if step in sources and step in members:
                raise
            if step not in sources:
                sources[step] = handoff_state.sealed_facts(root, step, base=base)
            if step not in members:
                members[step] = accepted_prefix.member(root, accepted_prefix.for_job(job), step)


def _assessment_original(handoff, *, sources):
    prior = handoff.get('previous_a')
    if prior is None:
        return None
    source = sources[prior['step']]
    seal, raw = source['seal'], source['raw_path']
    return dict(path=prior['original'], source=str(raw), size_bytes=seal['raw_ref']['size_bytes'], kind='scientific_original')


def require_task_view_version(job):
    """Diagnose an unsupported frozen non-review task before any consumer or model starts.

    Sealed historical originals stay readable by their original identity; a
    replay builds a new current task from them instead of running this record.
    """
    if job.get('formal_review'):return
    version=job.get('task_view_version')
    if type(version) is not int or version!=TASK_VIEW_VERSION:
        raise ValueError(f'Unsupported frozen scientific task view version {version!r}: this runtime runs only '
            f'version {TASK_VIEW_VERSION}. The frozen record is unchanged; build a new task from its sealed originals.')


def _role_lineage(job, parents=()):
    """Select role material from the same frozen view; indexes retain all facts."""
    import copy
    view=copy.deepcopy(job['history']['view'])
    breadth=(job.get('search') or {}).get('breadth')
    if job['role']=='W' and breadth is not None:
        rows=breadth['mechanisms']
        mechanisms=view['mechanisms']
        mechanisms['focus']=None
        mechanisms['authorized_count']=len(rows)
        mechanisms['overview']=[dict(number=str(row['ordinal']),mechanism_ref=row['mechanism_ref'],label=row['label'],
            status=row['status'],original='inputs/history/nodes/'+row['source_goal_id']+
                f'/{row["source_step"]:03d}/science.json') for row in rows[:4]]
        mechanisms['overview_omitted_count']=max(0,len(rows)-4)
        action=((job.get('search') or {}).get('focus') or {}).get('action')
        mechanisms['task_action']=action
        mechanisms['scope']=('Assigned shallow combination; each mechanism needs your own scientific finding or explicit obstacle.' if action=='screen' else
            'Assigned local '+str(action)+' task; findings and nominations cover only the assigned mechanisms. Do not repeat other mechanisms; their retained observations and gaps remain visible to A.')
        mechanisms['coverage_required_count']=len((job.get('search') or {}).get('coverage_obligation',[]))
        if 'admission_advice' in job['search']:
            mechanisms['admission']=job['search']['admission_advice']
        from .lineage import bounded_brief
        bounded_brief(view)
    # These routes share an exact sealed scientific producer, not necessarily
    # byte representation: history wraps the public conclusion in text pages.
    aliases={row['history_alias']:row['conclusion'] for row in parents if row.get('history_alias')}
    mechanisms=view['mechanisms']
    for rows in (view['recent'], mechanisms.get('overview',[]),
                 (mechanisms.get('unfinished_plan') or {}).get('remaining',[])):
        for row in rows:
            if row.get('original') in aliases:
                row['original']=aliases[row['original']]
    preview=view.get('research_preview')
    if isinstance(preview,dict):
        # Full candidate/clue memory belongs to its sealed scientific original.
        # Carry only the question, summary and next step, with exact navigation
        # and explicit omissions for every excluded semantic unit.
        view['research_preview']=_short_research_preview(preview)
    return view


def _short_research_preview(preview):
    """Short successor entry from an existing complete or compact public view."""
    from . import research_memory
    value=copy.deepcopy(preview)
    for key in ('candidates','clues','limitations'):
        value.setdefault(key,[])
    for key in ('summary','understanding','limitations','question','next_step','candidates','clues'):
        value.setdefault('omitted_'+key,0)
    if value.get('scientific_summary') is None and not value['omitted_summary']:
        value['scientific_summary']=first_sentence(value.get('current_understanding'),limit=None)
    selected=[row for row in research_memory.preview_rows(value)
        if row[0] in {'question','summary','next_step','diagnostic','update_diagnostic'}]
    return research_memory.fit_preview(research_memory.with_preview_rows(value,selected),max_bytes=2048)


def _compact_model_view(value):
    """Omit confirmed empty navigation while preserving unknowns and failures."""
    if isinstance(value,list):return [_compact_model_view(item) for item in value]
    if not isinstance(value,dict):return value
    result={}
    for key,item in value.items():
        item=_compact_model_view(item)
        if key=='status_counts' and isinstance(item,dict):
            item={status:count for status,count in item.items() if type(count) is not int or count!=0}
        if item==[] or item=={}:continue
        if type(item) is int and item==0 and (key=='count' or key.endswith('_count') or key.startswith('omitted_')):
            continue
        result[key]=item
    return result


def _task_execution_facts(value, *, final=False):
    """Keep unresolved calls and diagnostics; completed history stays at its index.

    Counts, scope, coverage, omissions and the index locator are recomputed by
    with_rows, so excluded completed rows remain explicitly accounted for.
    """
    if not isinstance(value,dict):return copy.deepcopy(value)
    from . import execution_facts
    rows=value.get('calls')
    if not isinstance(rows,list):return copy.deepcopy(value)
    def completed(row):
        if not isinstance(row,dict) or row.get('status') not in {'known_success','known_failed'}:return False
        # Missing/invalid science and process diagnoses still need exact-call
        # attention even when the process itself succeeded.
        if row.get('public_error') or row.get('scientific_result')!='available':return False
        if row.get('observation_basis')!='accepted_terminal':return False
        if row['status']=='known_success':return row.get('native_state') in (None,'succeeded')
        return (final and bool(value.get('navigation')) and value.get('scope',{}).get('kind')=='accepted_sources'
            and row.get('native_state') in (None,'failed'))
    retained=[row for row in rows if not completed(row)]
    value=copy.deepcopy(value if len(retained)==len(rows) else execution_facts.with_rows(value,retained))
    calls=[]
    for row in value['calls']:
        if isinstance(row,dict) and row.get('status') in {'known_success','known_failed'}:
            # A terminal diagnostic keeps identity, node, basis and cause; its
            # code version and locators stay in the exact indexed original.
            row={key:item for key,item in row.items() if key not in {'selected_code','native_attempt'}
                and not (key=='native_state' and item=='succeeded')
                and not (key=='navigation_availability' and item=='unavailable')
                and not (key=='result_access' and item=='not_directly_readable')}
        calls.append(row)
    value['calls']=calls
    value.pop('version',None)  # Producer format marker; scope and cutoff stay with the facts.
    if value.get('unresolved_calls')==0:
        for key in ('unresolved_shown','unresolved_omitted','unresolved_id_access'):
            value.pop(key,None)
    return value


def _task_research_notes(value):
    """Keep unknown coverage and concrete note originals within their view cap."""
    if not isinstance(value,dict):return copy.deepcopy(value)
    if (value.get('note_count')==0 and value.get('unavailable_note_count')==0
            and value.get('notes')==[] and value.get('unavailable_notes')==[]
            and value.get('coverage')=='accepted_scope' and value.get('revision_coverage')=='complete'
            and not value.get('diagnostic')):
        return None
    if isinstance(value.get('notes'),list):
        from . import research_notes
        return research_notes.fit_view(copy.deepcopy(value))
    return copy.deepcopy(value)


_TASK_RULE_KEYS = ('implementation_reuse','role_contract','final_response','breadth_response','delivery_selection',
    'closeout_response','stage_response','mechanism_identity','implementation_navigation')
# Keys added by the first-request brief from the same frozen producer values.
_TASK_BRIEF_KEYS = ('objective_text','objective_original','global_update_texts')
_TASK_COMMON_KEYS = ('role','question','global','parents','lineage','execution_facts','research_notes',
    'reading_order','user_guidance','supervision_request','execution_authority','engineering_repair',
    'repair_observation','control_request','control_diagnostics','input_selection_status',
    'reused_implementations','frozen_code','project','outputs','scratch',*_TASK_RULE_KEYS,*_TASK_BRIEF_KEYS)


def _task_scenario(job):
    """Interpret existing frozen task flags; no new control state."""
    if job.get('purpose')=='worker_consultation':return 'consultation'
    role=job.get('role')
    if role=='A' and (job.get('purpose')=='closeout' or job.get('final_only') or job.get('final_report')
            or delivery_review.scope(job)=='delivery_review'):
        return 'final'
    return {'W':'worker','A':'assessment'}.get(role,'ordinary')


def _review_action_allowed(job):
    """formal_review is projected only when this role's frozen schema offers it."""
    if job.get('role')!='A':return False
    if 'handoff_protocol' not in job:return True  # Sparse projection input: keep supplied capability facts.
    schema=result_schema(job['role'],job['handoff_protocol'],'selection' in job,**response_options(job))
    return 'formal_review' in ((schema['properties'].get('next_action') or {}).get('enum') or ())


def public_source_restrictions(job, value):
    """Restriction facts without the repeated boundary prose; None omits the field."""
    if not isinstance(value,dict):return None
    result={key:copy.deepcopy(item) for key,item in value.items() if key!='scope'}
    if (_task_scenario(job) in {'consultation','final'} or job.get('role') in {'H','E'}) and \
            result.get('restriction') in {'unknown','clear'}:
        return None  # No restriction applies to this role's scientific answer.
    return result


def _task_parent(row, *, question=''):
    if not isinstance(row,dict):return row
    row={key:copy.deepcopy(item) for key,item in row.items() if key!='history_alias'}
    request=row.get('decision_request')
    if (isinstance(request,dict) and question and all(isinstance(request.get(key),str) and request[key] in question
            for key in ('question','change_criterion'))):
        # The frozen question already quotes this request verbatim; keep its kind.
        row['decision_request']=dict(decision=request.get('decision'),text_in='question')
    summary=row.get('summary')
    result=row.get('scientific_result')
    if (isinstance(summary,str) and isinstance(result,str)
            and (summary==result or summary and result.startswith(summary+'\n\n'))
            and not row.get('summary_truncated') and not row.get('scientific_result_truncated')):
        row.pop('summary')
    return _compact_model_view(row)


def _task_lineage(job, lineage, *, scenario, parent_paths, parent_limitations, authored_parents, rendered=False):
    """Whitelisted lineage navigation: one entry per original, role-needed state only."""
    if not isinstance(lineage,dict):return lineage
    value=copy.deepcopy(lineage)
    for key in ('relationships','access'):
        value.pop(key,None)  # Declared graph counts and generic access prose are index facts.
    indexes=value.get('indexes')
    nodes=indexes.get('nodes') if isinstance(indexes,dict) else None
    if isinstance(indexes,dict) and (rendered or scenario=='final'):
        # The prompt follows one node index; the frozen task keeps named aliases
        # for planners and existing locator consumers.
        deduplicated={}
        for key,path in indexes.items():
            if path is None or key!='nodes' and path==nodes:continue
            if key not in deduplicated:deduplicated[key]=path
        value['indexes']=deduplicated
    mechanisms=value.get('mechanisms')
    if isinstance(mechanisms,dict):
        breadth=mechanisms.get('index')
        catalog=mechanisms.get('catalog')
        if isinstance(catalog,dict) and rendered:
            # The frozen catalog keeps its locator for task-file consumers.
            catalog={key:item for key,item in catalog.items()
                if key!='count' and not (key=='path' and catalog.get('path')==breadth)}
            if not catalog.get('max_ordinal'):catalog=None
            if catalog:mechanisms['catalog']=catalog
            else:mechanisms.pop('catalog')
        if mechanisms.get('availability')=='unavailable' and not mechanisms.get('count'):
            mechanisms.pop('index',None)
        if mechanisms.get('focus') is None:mechanisms.pop('focus',None)
        plan=mechanisms.get('unfinished_plan')
        if scenario in {'final','consultation','worker'}:
            # Queue/planning detail belongs to H and ordinary A planning.
            mechanisms.pop('unfinished_plan',None)
            if scenario!='worker':mechanisms.pop('overview',None);mechanisms.pop('overview_omitted_count',None)
        elif isinstance(plan,dict) and nodes is not None and plan.get('index')==nodes:
            plan.pop('index')
    candidates=value.get('candidates')
    if isinstance(candidates,dict):
        candidates.pop('scope',None)
        if job.get('role')!='A':candidates.pop('selection_protocol',None)
        if candidates.get('candidate_count')==candidates.get('count'):candidates.pop('candidate_count',None)
        if nodes is not None and candidates.get('index')==nodes:candidates.pop('index')
        for key in ('current_candidate','current','a_recommended','historical_a_recommendation',
                'actual_submission','actual','observed_actual_submission'):
            if key in candidates and candidates[key] is None:candidates.pop(key)
        nominations=candidates.get('nominations')
        if (isinstance(nominations,dict) and nominations.get('distinct_candidate_count') in (0,None)
                and not nominations.get('preview_in_index')
                and not any(nominations.get(key) for key in ('representatives','extras','gaps',
                    'pending_mechanisms','diagnostics'))):
            candidates.pop('nominations')
        if isinstance(candidates.get('nominations'),dict) and job.get('role')!='A':
            candidates['nominations'].pop('scope',None)  # A selects across nominations; others navigate.
        if scenario=='consultation':value.pop('candidates')
    preview=value.get('research_preview')
    if isinstance(preview,dict):
        source=preview.get('source') if isinstance(preview.get('source'),dict) else {}
        step=source.get('source_step')
        diagnosed=any(preview.get(key) for key in ('update_diagnostics','diagnostics'))
        if (scenario=='final' and type(step) is int and not diagnosed
                and f'inputs/parents/{step:03d}/conclusion.json' in parent_paths):
            value.pop('research_preview')  # The same reviewed W conclusion is a direct parent.
        else:
            # memory_source stays: the renderer omits it when it names the same original.
            preview.pop('interpretation',None)
            for key in ('update_source','scientific_summary','current_understanding','question','next_step'):
                if key in preview and preview[key] is None:preview.pop(key)
            if (scenario=='worker' and type(step) is int and preview.get('limitations')
                    and parent_limitations.get(f'inputs/parents/{step:03d}/conclusion.json')==preview['limitations']):
                preview.pop('limitations')  # The same W's whole caveats are shown on its parent row.
                preview['limitations_in']=f'inputs/parents/{step:03d}/conclusion.json'
    recent=value.get('recent')
    if isinstance(recent,list):
        # An excerpt of a parent whose authored result is already shown is the same original.
        value['recent']=[row for row in recent if not (isinstance(row,dict) and row.get('original') in authored_parents)]
    if scenario=='final':
        value.pop('implementation_options',None);value.pop('implementation_options_omitted_count',None)
    return _compact_model_view(value)


def _whitelist_task_view(job, view, *, select_keys=True):
    """Role/scenario whitelist over already supplied public facts; never acquires originals.

    The task producer selects keys. A renderer passes select_keys=False: the
    frozen task was already selected, so only the same value rules apply.

    Kept semantics: unknown coverage, null balances, explicit zero counts used as
    call facts, nonzero omissions, binding fields (global.updates, parents,
    consultation, assessment_handoff) and unresolved call reconciliation.
    """
    scenario=_task_scenario(job)
    role=job.get('role')
    allowed=set(_TASK_COMMON_KEYS)
    if scenario=='consultation':allowed.add('consultation')
    if role=='A':
        allowed|={'assessment_handoff','closeout','candidate_audit','delivery_comparison','audit_capability',
            'formal_review_capability','formal_review_feedback','configured_delivery','source_restrictions'}
    elif role=='W':
        allowed|={'candidate_nomination_policy','candidate_nomination_mechanisms','experiment_execution',
            'managed_execution_wait','source_restrictions'}
    elif role in {'H','E'}:
        allowed.add('source_restrictions')
        if role=='H' and scenario!='consultation':allowed.add('experiment_execution')
    if role is None or not select_keys:
        allowed=set(view)  # Value rules only.
    parent_rows=[row for row in view.get('parents',[]) if isinstance(row,dict)]
    parent_paths={row.get('conclusion') for row in parent_rows}
    authored_parents={row.get('conclusion') for row in parent_rows
        if any(isinstance(row.get(key),str) for key in ('summary','scientific_result'))}
    parent_limitations={row.get('conclusion'):row.get('limitations') for row in parent_rows
        if not row.get('limitations_omitted_count')}
    question=view.get('question') if isinstance(view.get('question'),str) else ''
    result={}
    for key,value in view.items():
        if key not in allowed or key=='public_root':continue
        value=copy.deepcopy(value)
        if key=='formal_review_capability':
            if not isinstance(value,dict) or value.get('choices') is None or not _review_action_allowed(job):continue
        elif key=='formal_review_feedback':
            if not value:continue
        elif key=='audit_capability':
            if isinstance(value,dict) and value.get('available') is False:continue
        elif key=='configured_delivery':
            if not isinstance(value,dict) or value.get('configured') is not True:continue
        elif key=='source_restrictions':
            value=public_source_restrictions(job,value)
            if value is None:continue
        elif key=='delivery_comparison':
            if isinstance(value,dict) and value.get('rows')==[]:continue
        elif key=='closeout':
            if isinstance(value,dict) and isinstance(value.get('comparison'),dict) and value['comparison'].get('rows')==[]:
                value.pop('comparison')
        elif key=='input_selection_status':
            if value=='applied':continue  # Only a non-applied selection changes the task.
        elif key=='parents' and isinstance(value,list) and not select_keys:
            # The frozen rows stay exact for binding consumers; the prompt omits aliases and zeros.
            value=[_task_parent(row,question=question) for row in value]
        elif key=='lineage':
            value=_task_lineage(job,value,scenario=scenario,parent_paths=parent_paths,
                parent_limitations=parent_limitations,authored_parents=authored_parents,rendered=not select_keys)
        elif key=='execution_facts':
            value=_compact_model_view(_task_execution_facts(value,final=scenario=='final'))
        elif key=='research_notes':
            value=_task_research_notes(value)
            if value is None:continue
            value=_compact_model_view(value)
        elif key in {'control_diagnostics','reused_implementations','frozen_code'} and not value:
            continue
        result[key]=value
    return result


def science_view(job, root=None):
    """Independent presentation entrypoint; build passes its existing facts."""
    parents={}
    qualified=[]
    review_binding=None
    if root is None or job.get('fork_source') is not None:
        policy={}
    else:
        root=Path(root)
        base=settings(root)
        from . import accepted_budget
        head=accepted_budget.load(root,base=base)
        policy=settings_for_job(root,job,base=base,head=head)
        if not job.get('formal_review'):
            from . import accepted_prefix
            sources,members={},{}
            registration = _active_inputs(root, workspace(root, job['step']))
            for ref in job['direct_refs']:
                step=int(Path(ref['path']).parts[2])
                source=_load_parent_source(root,step,base=base,head=head,sources=sources,members=members,
                    prefix=accepted_prefix.for_job(job))
                parents[step]=dict(facts=source,member=members[step],
                    public=_accept_parent_public(root,job,ref,source=source,registration=registration))
        from . import formal_review
        if job.get('formal_review'):
            review_binding=formal_review.input_binding(root,job['formal_review'])
        owners=[row['facts']['owner'] for row in parents.values()]
        for reference in job.get('execution_qualifications', [])[:3]:
            _, proof=formal_review._receipt_original(root,reference,base=base,owners=owners)
            qualified.append(proof['subject']['material']['path'])
    return _science_view(job,root,parent_sources=parents,policy=policy,qualified_materials=qualified,review_binding=review_binding,
        execution_fact_view=job.get('history',{}).get('execution_facts'))


def _validate_worker_consultation(job, requester):
    """Validate the owner's already-loaded exact W question and return scope."""
    target=job.get('evidence_return') or {}
    expected={'H':'revise_h','A':'review','E':'extract'}.get(job['role'])
    source=requester['job'] if requester is not None else {}
    payload=requester['payload'] if requester is not None else {}
    if (expected is None or set(target)!={'role','step'} or target.get('role')!='W'
            or type(target.get('step')) is not int or not 0<target['step']<job['step']
            or source.get('step')!=target['step'] or source.get('role')!='W'
            or payload.get('stage_intent')!=expected
            or not any(ref['path']==f'inputs/parents/{target["step"]:03d}/conclusion.json' for ref in job['direct_refs'])):
        raise ValueError('Worker consultation lost its exact authored requester')
    question=payload.get('consultation_question')
    if (not isinstance(question,str) or not question.strip() or job.get('consultation_question')!=question
            or any(source.get(key) or job.get(key) for key in ('final_only','final_report','formal_review',
                'engineering_repair','author_correction','correction_request'))
            or job['role']=='A' and source.get('worker_review_consultation') is False
            or source.get('purpose') is not None or source.get('evidence_return') is not None):
        raise ValueError('Worker consultation changed its original question or research scope')


def consultation_view(job):
    """Project the existing purpose and exact return binding, without new state.

    Advice/extraction scope is stated once by the role guidance and question.
    """
    if job.get('purpose')!='worker_consultation':return None
    return dict(purpose='worker_consultation',
        question=job['consultation_question'],
        requester=f'inputs/parents/{job["evidence_return"]["step"]:03d}/conclusion.json',
        return_role='W')


def _frozen_code_view(root, job, *, producers=None):
    """Describe the two accepted-code mounts using public candidate handles."""
    if (root is None or job.get('formal_review') or job.get('project') is not None
            or job.get('role') not in {'A','W','H'} or not job.get('material_refs')):
        return None
    from . import candidate_refs, handoff_state, shared_input_views
    steps={group['list_ref']['step'] for group in job['material_refs']}
    if producers is None or not steps.issubset(producers):
        producers=handoff_state.load_material_sources(root,job['material_refs'],
            sources={} if producers is None else dict(producers))
    # Validation caches can also contain direct parents and requester inputs.
    # Only this job's frozen material producers own the advertised code views.
    producers={step:producers[step] for step in steps}
    bundle=shared_input_views.parent_code_bundle(root,job,producers=producers)
    if bundle is None:return None
    references=candidate_refs.for_job(job)
    def public_row(row, *, latest=False):
        value={key:row[key] for key in ('step','call_id','commit','entry','selection','tag')}
        candidates=[references[identity] if identity in references else
            candidate_refs.public_reference(root,job,identity) for identity in row['candidates']]
        if candidates or not latest:value['candidates']=candidates
        if latest:value['path']=row['path']
        return value
    versions=bundle['candidate_versions']
    latest=bundle['latest']
    latest_hint=(f"Latest frozen code is at {latest['path']}." if latest['selection']=='file'
        else 'Latest frozen code is in inputs/code.')
    value=dict(latest=public_row(latest,latest=True),history_git='inputs/code.git',
        commit_count=len(bundle['history_commits']),
        read_hint=latest_hint+' Inspect any accepted call commit with git --git-dir=inputs/code.git show <commit>:<file> or diff <c1> <c2>.',
        versions=[public_row(row) for row in versions[-16:]])
    if len(versions)>16:value['versions_omitted_count']=len(versions)-16
    return value


def project_view(job):
    view = dict(base_root=job['project']['base_root'],
            editable=job['project']['editable'], scratch=job['project']['scratch'], outputs=job['project']['outputs'],
            base_view='Whole base directory is readonly, including untracked and ignored files; root .git is masked. Declared editable, scratch and output directories receive explicit task mounts.',
            code='Author only within declared editable directories. Managed runs use one retained code version.',
            seed={'selected_commit':'Draft initialized from the exact selected original code version.',
                  'frozen_base':'Draft initialized from frozen base editable files because no unique original code version was selected.',
                  'existing_draft':'Existing current draft was preserved; it is not asserted to match a parent commit.'}.get(
                      job.get('project_code_seed',{}).get('source')),
            writes='Use declared scratch for temporary files and outputs for retained results. Other project paths are readonly; move failed writes into the declared directories.')
    if job.get('project_view') == 'macos_links_v1':
        view.update(base_root='inputs/project',
            base_view='Use paths relative to inputs/project/ for base files. The view uses links and excludes the root .git directory. Follow the declared write limits.',
            code='Use project/ for the Worker draft within declared editable directories. Managed runs use frozen code in a private project tree. Use paths relative to the working directory instead of resolving links.')
    return view


def _science_view(job, root, *, parent_sources, policy, qualified_materials, execution_fact_view,
                  material_sources=None, review_binding=None):
    from .protocol import require_job_format
    require_job_format(job)
    if job.get('fork_source') is not None:
        from . import fork_runtime
        return fork_runtime.selected_science_view(root, job)
    from . import formal_review, user_guidance
    if job.get('formal_review'):
        view = dict(formal_review.public_from_binding(job,review_binding), **user_guidance.public(job))
        view['review'] = {key: value for key, value in view['review'].items() if key != 'instruction'}
        view['role_contract']=job['role_purpose_instruction'] if 'role_purpose_instruction' in job else guidance.role_contract(job)
        return view
    protocol = job['handoff_protocol']
    question = job['instruction']
    ordinary = (delivery_review.scope(job) is None and job.get('purpose') is None and not any(job.get(key) for key in
        ('final_report', 'final_only', 'engineering_repair', 'author_correction', 'correction_request')))
    if ordinary and job['role']=='W':
        question=job['instruction']+('\nThis is your research session. Build on the retained originals and candidate memory. '
            'Early exploration does not need a candidate or a mature hypothesis.')
    if job.get('scientific_work_unit'):
        question += '\nWork unit: ' + job['scientific_work_unit']
    if job.get('selection_protocol', 0) != job['history']['view']['candidates'].get('selection_protocol', 0):
        raise ValueError('Frozen selection projection differs from its task marker')
    request = None
    if job.get('author_correction'):
        from . import semantic
        request = semantic.public_request(root, job)
    audit = None
    if job.get('candidate_audit') is not None:
        from . import candidate_audit
        audit = candidate_audit.public_receipt(root, job['candidate_audit'])
    audit_capability = None
    if job['role'] == 'A' and root is not None:
        from . import candidate_audit
        available = candidate_audit.enabled(policy)
        audit_capability = dict(available=available,
            unavailable_reason=None if available else 'candidate_audit_disabled')
    from . import shortlist
    closeout = None
    if job.get('purpose') == 'closeout' and job['role']=='A':
        from . import delivery
        closeout = dict(source_cutoff=job['source_cutoff'],
            sources=delivery.public_sources(job['delivery_sources'], job['history']['view']['candidates'].get('adapter_audits', []),
                nominated_ids=job['history'].get('candidate_nomination_ids')))
        if job['delivery_sources'].get('catalogue'):
            closeout['sources']['catalogue'] = 'inputs/delivery-candidates.json'
        if job.get('stopped_candidates') is not None:
            from . import stopped_candidates
            closeout['stopped_worker']=dict(stopped_candidates.public_view(job['stopped_candidates']),
                catalogue='inputs/delivery-candidates.json')
        if job.get('selection') is not None:
            from . import shortlist
            closeout['comparison']={key:value for key,value in shortlist.public_table(root,job['selection']).items() if key!='fields'}
    priorities={
        'H':('W','A','E','H'), 'W':('W','H','A','E'),
        'A':('W','E','H','A'), 'E':('A','H','W','E')}
    parents=[_parent_view(job,ref,source=parent_sources[int(Path(ref['path']).parts[2])] if root is not None else None,
        limitation_bytes=1024//max(1,len(job['direct_refs']))) for ref in job['direct_refs']]
    order=priorities[job['role']]
    if job['role']=='E' and (job.get('evidence_return') or {}).get('role') in order:
        requester=job['evidence_return']['role']
        order=(requester,*[role for role in order if role!=requester])
    parents.sort(key=lambda row:order.index(row['role']) if row.get('role') in order else len(order))
    from . import engineering
    view = {key: value for key, value in {
        'role': job['role'], 'question': question,
        **(dict(consultation=consultation_view(job)) if job.get('purpose')=='worker_consultation' else {}),
        **(dict(supervision_request=supervision_binding(job['supervision_request'],step=job['step'],
            supervision_policy_version=(policy.get('supervision_policy') or {}).get('version'),
            supervision_budget_basis=policy.get('supervision_budget_basis')))
           if job.get('supervision_request') is not None else {}),
        **user_guidance.public(job),
        **(dict(formal_review_capability=dict(enabled=True,
            choices=formal_review.public_choices(root,job)),
            formal_review_feedback=formal_review.feedback(root,job))
           if job.get('formal_review_version')==1 and job.get('purpose')!='worker_consultation' and not guidance.advisory_assessment(job) else {}),
        **(dict(source_restrictions=job['source_restrictions']) if 'source_restrictions' in job else {}),
        **(dict(execution_authority=dict(status='trusted_gate_required' if policy.get('execution_resource_policy') else 'authority_only_production_gate_unavailable',
            qualified_materials=qualified_materials[:3],
            qualified_materials_omitted_count=max(0, len(job.get('execution_qualifications', [])) - 3)))
           if job.get('execution_authority') is not None else {}),
        **(dict(engineering_repair=engineering.public(job['engineering_repair'])) if job.get('engineering_repair') else {}),
        **(dict(repair_observation=dict(mechanism_ref=job['search']['focus']['mechanism_ref'],
            source_step=job['search']['repair_source']['step'],call_id=job['search']['repair_source']['call']['call_id'],
            status=job['search']['repair_source']['call']['status'],
            authorization_step=job['search']['repair_authorization']['step'],
            scope='Scientific repair under current H; known_success/known_failed are terminal history, not lifecycle restoration. Old findings retain their original H version and limitations.'))
           if (job.get('search') or {}).get('repair_source') is not None else {}),
        **(dict(candidate_nomination_policy=job['candidate_nomination_policy'],
            candidate_nomination_mechanisms=job['candidate_nomination_mechanisms'])
           if job.get('candidate_nomination_mechanisms') else {}),

        **(dict(assessment_handoff=job['assessment_handoff']) if 'assessment_handoff' in job else {}),
        'global': dict(objective='inputs/global/objective.md',
                       updates=[row['path'] for row in job['global_materials'][1:]]),
        **(dict(project=project_view(job)) if job.get('project') is not None else {}),
        **(dict(configured_delivery=job['configured_delivery']) if 'configured_delivery' in job else {}),
        'parents': parents,
        **(dict(execution_facts=execution_fact_view) if execution_fact_view is not None else {}),
        **(dict(research_notes=job['history']['research_notes'])
           if job.get('history',{}).get('research_notes') is not None else {}),
        'reused_implementations':[dict(label=row['label'],path=row['material']['path']) for row in job.get('selected_inputs',[])],
        'frozen_code': _frozen_code_view(root,job,producers=material_sources),
        'lineage': _role_lineage(job,parents),
        'input_selection_status': job['input_selection_status'], 'control_diagnostics': job['control_diagnostics'],
        **(dict(control_request=request)
           if job.get('author_correction') else {}),
        **(dict(closeout=closeout) if closeout is not None else {}),
        **(dict(candidate_audit=audit) if audit is not None else {}),
        **(dict(audit_capability=audit_capability) if audit_capability is not None else {}),
        **(dict(delivery_comparison={key:value for key,value in shortlist.public_table(root,job['selection']).items() if key!='fields'})
           if job['role']=='A' and job.get('purpose') is None and job.get('selection') is not None else {}),
        **response_instructions(job),
        **(dict(experiment_execution=('Host-configured registered W execution is available; only calls through the provided experiment command are recorded. Native scratch shell remains available.'
            if job['experiment_mode'] == 'local' else 'External launcher owns experiment configuration; native shell commands are not automatically recorded.'))
            if 'experiment_mode' in job else {}),
        **(dict(managed_execution_wait=job['managed_execution_wait'])
            if 'managed_execution_wait' in job else {}),
        'outputs': 'artifacts/', 'scratch': 'work/',
    }.items() if value}
    indexes=(view.get('lineage') or {}).get('indexes',{})
    view['reading_order']=(('Retained research: lineage.indexes.research. ' if indexes.get('research') else '')
        +'Omitted history: lineage.indexes and next_page; aliases name one original, readable without client query support.')
    from . import candidate_refs
    view=candidate_refs.public_fields(view,candidate_refs.for_job(job))
    return _whitelist_task_view(job,view)


@dataclass
class CurrentInventory:
    """Accepted facts for this stopped attempt within one control operation."""
    root: Path
    job: dict
    record: Path
    attempt: int
    managed_calls: list
    scientific_outputs: dict
    input_coverage: list | None = None
    additional_inputs: bool = False
    delivery: dict | None = None
    checkpoint: dict | None = None
    stage_end: dict | None = None
    materials: list = field(default_factory=list)
    mutable_materials: list = field(default_factory=list)
    observation: dict | None = None
    science_available: bool = False
    selected_inputs: list = field(default_factory=list)
    selection_diagnostics: list = field(default_factory=list)
    output_error: Exception | None = None
    policy: dict | None = None
    native_intent: dict | None = None
    native_outcome: dict | None = None
    base: dict | None = None
    head: object | None = None
    task_ref: dict | None = None
    configuration_revision: dict | None = None
    chain: list = field(default_factory=list)
    intents: list = field(default_factory=list)
    process_receipts: dict = field(default_factory=dict)
    payload: dict | None = None
    raw_sha256: str | None = None
    science_error: Exception | None = None
    interpretation: dict | None = None
    caller_correction: dict | None = None
    file_correction: dict | None = None
    observation_document: dict | None = None
    observation_inputs: dict | None = None
    native_meter: dict | None = None
    material_sources: dict = field(default_factory=dict)
    redundant_materials: list = field(default_factory=list)
    research_state: dict | None = None
    review_binding: dict | None = None
    inherited_supervision_admission: bool = False
    managed_call_metadata: dict = field(default_factory=dict)
    execution_fact_view: dict | None = None
    research_note_records: list = field(default_factory=list)
    research_note_view: dict | None = None
    research_note_diagnostics: list = field(default_factory=list)
    author_verified: tuple | None = None


def _repair_source_facts(intents,receipts):
    """Observe only originals explicitly consumed by this unsealed repair chain."""
    sources={}
    observed={}
    for number,intent in enumerate(intents[1:],1):
        request=intent.get('work_repair') or intent.get('output_repair')
        if request is None:continue
        source_attempt=(request['source_attempt']
            if isinstance(request,dict) and type(request.get('source_attempt')) is int
            and 0<=request['source_attempt']<number else number-1)
        if source_attempt in observed:
            sources[number]=observed[source_attempt]
            continue
        prior,_,outcome,_,_=receipts[source_attempt]
        raw=prior/'science-output.json'
        missing=outcome.get('output_status')=='missing'
        try:raw_stat=raw.lstat()
        except FileNotFoundError:raw_stat=None
        pending_present=False
        if missing:
            try:(prior/'result.pending.json').lstat()
            except FileNotFoundError:pass
            else:pending_present=True
        sources[number]=dict(raw_present=raw_stat is not None,
            raw_ref=dict(path=str(raw.absolute()),size_bytes=raw_stat.st_size)
                if not missing and raw_stat is not None and stat.S_ISREG(raw_stat.st_mode) else None,
            pending_present=pending_present)
        observed[source_attempt]=sources[number]
    return sources


def accept_current_inventory(root: Path, step: int):
    """The sole current-node observation/acceptance owner after writers stop."""
    from . import execution, worker_delivery, history, checkpoint, handoff_state, accepted_budget
    from .output_repair import OutputRepairRequired
    root=Path(root)
    material_sources = {}
    base=settings(root)
    head=accepted_budget.load(root,base=base)
    retained=read_accepted_task(root,step,head=head,members=('job','result_schema'))['job']
    job,review_binding=handoff_state.material_input_facts(root,retained,sources=material_sources,base=base,source=None)
    if (root/'native-evidence'/f'{step:03d}'/'result-identity.json').exists():
        raise ValueError('Sealed scientific facts must be read from their accepted result')
    policy=settings_for_job(root,job,base=base,head=head)
    from .protocol import require_current_job
    require_current_job(root,base=base,job=job,retained=retained,policy=policy)
    task_ref=record_ref(root/'jobs'/f'{step:03d}.json')
    accepted=list(execution.accepted_intents_from_facts(root,step,job=job,base=base,
        policy=policy,head=head,task_ref=task_ref))
    if not accepted:regular(execution.origin(root,step)/'native-intent.json')
    chain=[path for path,_ in accepted]
    intents=[value for _,value in accepted]
    record=execution.record_from_chain(chain)
    intent=intents[-1]
    original_outcome=read(regular(record/'native-outcome.json'))
    receipts=worker_delivery._writers_stopped(root,job,record,chain=chain,
        intent=intent,outcome=original_outcome)
    meter=read(regular(record/'usage.json')) if (record/'usage.json').exists() else None
    terminal_evidence=None
    if _native_outcome_candidate(original_outcome):
        from . import backends
        terminal_evidence=backends.outcome_provider(original_outcome).acquire_terminal_evidence(record,original_outcome)
    outcome=_native_outcome(record,original_outcome,meter=meter,terminal_evidence=terminal_evidence)
    head=accepted_budget.accept_terminal_from_base(root,step,record,base=base,meter=meter,
        unknown=meter is None or step in outcome.get('usage',{}).get('unknown_steps',[]),
        metering=outcome.get('metering'))
    raw=record/'science-output.json';pending=record/'result.pending.json'
    if (not raw.exists() and not raw.is_symlink() and pending.exists() and not pending.is_symlink()
            and outcome.get('returncode')==0 and outcome.get('stop_reason') is None
            and outcome.get('cleanup')=='observed_group_cleaned'
            and outcome.get('raw_ref')==dict(path=str(raw),size_bytes=regular(pending).stat().st_size)):
        os.link(regular(pending),raw,follow_symlinks=False)
    inventory=CurrentInventory(root,job,record,len(chain)-1,[],{},policy=policy,
        native_intent=intent,native_outcome=outcome,native_meter=meter,base=base,head=head,task_ref=task_ref,
        configuration_revision=job.get('configuration_revision'),chain=chain,intents=intents,
        process_receipts=receipts,material_sources=material_sources)
    terminal_receipts=None
    if len(chain)>1 and outcome.get('returncode')==0 and not outcome.get('stop_reason'):
        from . import author_closeout
        if author_closeout.author_intent(intent):
            inventory.author_verified=author_closeout.verify_intent(root,job,intent)
        # Real terminal consumption is already accepted above. A changed repair
        # original blocks publication, including another missing-output repair,
        # without discarding the current paid turn or replaying old diagnostics.
        terminal_receipts=execution.terminal_receipts_for_inventory(root,job,inventory,
            original_outcome=original_outcome,meter=meter)
        repair_sources=_repair_source_facts(intents,terminal_receipts)
        execution.validate_repair_sources_from_facts(job,intents,receipts=terminal_receipts,
            sources=repair_sources,policy=policy)
    calls=(history._observe_managed_calls_for_inventory(root,job,inventory=inventory)
        if history._managed_config_for_inventory(job,inventory) else [])
    history._validate_managed_for_inventory(root,job,calls,inventory=inventory)
    inventory.managed_calls=calls
    ending=record/'stage-end.json'
    if ending.exists():
        inventory.stage_end=checkpoint.validate_stage_end_from_facts(read(regular(ending)),
            binding=checkpoint._binding_for_inventory(root,job,record,inventory),
            checkpoint_ref=record_ref(record/'checkpoint.json'),raw_ref=outcome.get('raw_ref'))
        error=inventory.stage_end.get('public_error')
        if error is not None:
            if error['call_id'] not in inventory.managed_call_metadata:
                raise ValueError('Scientific stage ending lost its exact accepted execution call')
            inventory.managed_call_metadata[error['call_id']]['public_error']=error
    from . import worker_research
    if worker_research.applicable(job):
        from . import experiment_client
        from .protocol import stage_scope_for_job
        inventory.research_state=worker_research.load(dict(worker_research_enabled=True,
            worker_research_goal_id=policy['goal_id'],
            scope=stage_scope_for_job(root,job,task_ref=task_ref),
            record_dir=str(experiment_client._record_directory_from_facts(root,step,job)),
            breadth=(job.get('search') or {}).get('breadth'),
            worker_research_seed=((job.get('search') or {}).get('worker_research') or {}).get('seed',[])))
    inventory.scientific_outputs={row['call_id']:history._observe_scientific_outputs_for_inventory(root,job,row,inventory=inventory)
        for row in calls if row['status'] in {'known_success','known_failed'}}
    from . import execution_facts
    presentation_facts=[]
    for row in calls:
        metadata=inventory.managed_call_metadata[row['call_id']]
        presentation_facts.append(execution_facts.accepted_fact(call_id=row['call_id'],status=row['status'],
            accepted=metadata['accepted'],observed=metadata['observed'],
            outputs=inventory.scientific_outputs.get(row['call_id']),
            observation_basis='accepted_terminal' if metadata['observed'] is not None else 'accepted_call',
            native_state=(row.get('execution') or {}).get('native_state'),
            public_error=metadata.get('public_error')))
    fact_scope=dict(kind='stopped_worker',node=f'{job["role"]}{step:03d}',attempt=inventory.attempt)
    public_refs={}
    work=workspace(root,step)
    for row in calls:
        call_id=row['call_id']
        observed=inventory.managed_call_metadata[call_id]['observed'] or {}
        slots=[]
        for output in inventory.scientific_outputs.get(call_id,[]):
            alias=Path('work/retained-experiments')/call_id/'outputs'/output['name']
            slots.append(dict(name=output['name'],source=str(work/alias),path=alias.as_posix()))
        public_refs[call_id]=dict(result=execution_facts.output_refs(
            observed_outputs=observed.get('scientific_outputs',[]),published_slots=slots))
    try:
        inventory.execution_fact_view=execution_facts.render(facts=presentation_facts,
            scope=fact_scope,public_refs=public_refs,
            coverage='accepted_scope' if history._managed_config_for_inventory(job,inventory) else 'unknown',
            omitted_calls=0 if history._managed_config_for_inventory(job,inventory) else None)
    except (ValueError,TypeError,OverflowError):
        # Original identity/status acceptance above remains strict. Presentation
        # capacity or optional metadata must not erase an accepted result.
        inventory.execution_fact_view=execution_facts.unavailable(scope=fact_scope)
    if job['role']=='W':
        from . import research_notes,experiment_client
        from .protocol import stage_scope_for_job
        note_config=dict(scope=stage_scope_for_job(root,job,task_ref=task_ref),
            record_dir=str(experiment_client._record_directory_from_facts(root,step,job)))
        note_acquisition={}
        try:
            note_acquisition=research_notes.load(note_config,
                accepted_calls={identity:metadata['accepted']
                    for identity,metadata in inventory.managed_call_metadata.items()},
                accepted_attempts=[dict(number=number,execution_key=(task_ref if number==0 else
                    dict(path=str(path/'native-intent.json')))) for number,path in enumerate(chain)])
            inventory.research_note_records=note_acquisition['records']
            inventory.research_note_diagnostics=note_acquisition['unavailable_notes']
        except (OSError,ValueError,TypeError,KeyError,UnicodeError,OverflowError):
            inventory.research_note_diagnostics=[dict(note_id=None,diagnostic='research_note_inventory_unavailable')]
        try:
            inventory.research_note_view=research_notes.render(inventory.research_note_records,
                scope=fact_scope,public_refs={row['note_id']:row['public']
                    for row in inventory.research_note_records},unavailable_notes=inventory.research_note_diagnostics)
            if note_acquisition.get('public_index') is not None:
                inventory.research_note_view['navigation']=[note_acquisition['public_index']]
                inventory.research_note_view['access']=(
                    'Rows and omissions are frozen at this stopped attempt. The linked same-task live index '
                    'and its directory may include later attempts; exact note originals remain immutable.')
            # Bound the final composite, including owner-supplied navigation.
            # Only previews are trimmed; accepted counts and exact access stay.
            inventory.research_note_view=research_notes.fit_view(inventory.research_note_view)
        except (OSError,ValueError,TypeError,KeyError,UnicodeError,OverflowError):
            # Notes are optional author claims. Required original call identity
            # has already been accepted above and remains strict.
            inventory.research_note_view=None
    needs_checkpoint=(job['role']=='W' and (checkpoint.enabled_for_policy(job,settings=policy)
        or worker_delivery.applicable(job) or job.get('managed_execution_wait')))
    if not raw.exists():
        if needs_checkpoint:inventory.checkpoint=checkpoint._capture(root,job,record,inventory=inventory)
        return inventory
    inventory.science_available=True
    input_facts=load_validated_input_facts(root,workspace(root,step),job,base=base,policy=policy,head=head,
        sources=material_sources, review_binding=review_binding)
    inventory.review_binding=input_facts.get('review_binding')
    inventory.inherited_supervision_admission=input_facts.get('inherited_supervision_admission',False)
    authored=None
    try:
        from . import candidate_refs
        from . import author_closeout
        source_evidence={}
        authored=science_payload(raw,job['role'],job['handoff_protocol'],
            'selection' in job,source_evidence=source_evidence,
            **response_options(job,author_closeout=author_closeout.author_intent(intent)))
        inventory.raw_sha256=source_evidence['raw_sha256']
        payload=_current_candidate_payload(root,job,authored,inventory=inventory)
        inventory.payload=payload
        inventory.selected_inputs=_accept_selected_inputs(workspace(root,step),payload,job,inventory.selection_diagnostics,
            _policy=inventory.policy,_sources=material_sources)
    except OutputRepairRequired as error:
        # The existing bounded output-repair owner diagnoses malformed science;
        # no selection or scientific qualification is inferred from it here.
        inventory.output_error=error
        if authored is None:inventory.science_error=error
    if inventory.payload is not None:
        from . import search
        inventory.interpretation=(search._interpret_from_facts(root,job,inventory.payload,
            policy=policy,state=search.current_state(root,job,inventory.payload),
            selected_inputs=inventory.selected_inputs)
            if policy.get('search_policy') is not None and not job.get('formal_review') and not job.get('final_report')
            else dict(focus=None,allocation=None,diagnostics=[]))
    if terminal_receipts is not None:
        execution.accept_current_terminal_for_inventory(root,job,inventory,receipts=terminal_receipts)
    inventory.input_coverage=history._accept_managed_input_coverage(root,job,calls) if calls else None
    if worker_delivery.repair_applicable(job) and (record/'science-output.json').exists():
        from . import author_closeout
        is_author=any(author_closeout.author_intent(item) for item in intents[1:])
        inventory.caller_correction=None if is_author else worker_delivery._caller_correction(root,job,record)
        inventory.file_correction=worker_delivery._file_correction(root,job,inventory=inventory)
        inventory.delivery=worker_delivery._capture(root,job,record,inventory=inventory)
    if needs_checkpoint:
        inventory.checkpoint=checkpoint._capture(root,job,record,inventory=inventory)
    try:
        inventory.materials,inventory.mutable_materials=_material_inventory(root,step,inventory=inventory)
    except OutputRepairRequired as error:
        if inventory.output_error is None:inventory.output_error=error
    return inventory


def accept_recovery_call(root, job, call_id, *, context=None):
    """Accept only this operation's newly changed original execution facts."""
    from . import history
    rows=history._observe_managed_calls(root,job,call_ids=[call_id],context=context)
    if len(rows)!=1 or rows[0]['call_id']!=call_id:
        raise ValueError('Recovered original accepted record is unavailable')
    history._validate_managed(root,job,rows,context=context)
    return rows[0]


def material_inventory(root: Path, step: int, *, inventory):
    """Validate stopped-node originals and layout without changing permissions."""
    job=read(regular(root/'jobs'/f'{step:03d}.json'))
    if inventory.root!=root or job_record(inventory.job)!=job:
        raise ValueError('Current inventory belongs to another task or attempt')
    _inventory_identity(root,step,inventory)
    if inventory.policy is None:
        raise ValueError('Current inventory requires its produced policy')
    _current_inventory_head(root,step,inventory)
    return _material_inventory(root,step,inventory=inventory)


def _inventory_identity(root,step,inventory):
    """Check the owner's explicit binding without loading another chain."""
    root=Path(root)
    origin=host_record(workspace(root,step))
    expected=origin if inventory.attempt==0 else origin/'continuations'/f'{inventory.attempt:03d}'
    if (inventory.root!=root or inventory.job.get('step')!=step or inventory.record!=expected
            or inventory.job.get('configuration_revision')!=inventory.configuration_revision
            or inventory.chain and (inventory.chain[-1]!=inventory.record
                or len(inventory.chain)-1!=inventory.attempt)):
        raise ValueError('Current inventory belongs to another task or attempt')


def _current_inventory_head(root,step,inventory):
    """Admit this exact stopped attempt at an independent public boundary."""
    from . import accepted_budget
    _inventory_identity(root,step,inventory)
    base=inventory.base if inventory.base is not None else settings(root)
    head=accepted_budget.load(root,base=base)
    current=head.current_job
    relative=inventory.record.relative_to(root).as_posix()
    point=head.row('attempt/'+relative.replace('/',':'))
    if (current is None or current['step']!=step or current['native_record']!=relative
            or current['job_ref']!=inventory.task_ref or point is None or point['step']!=step
            or point['intent']!=inventory.native_intent or point['status']!='closed'):
        raise ValueError('Current inventory belongs to another task or attempt')
    inventory.head=head
    return head


def _validate_current_inventory_owner(root,step,inventory,*,head):
    """Consume the terminal writer's exact current owner without opening rows."""
    _inventory_identity(root,step,inventory)
    if head is None:
        raise ValueError('Current inventory requires its produced accepted head')
    current=head.current_job
    relative=inventory.record.relative_to(root).as_posix()
    if (current is None or current['step']!=step or current['native_record']!=relative
            or current['job_ref']!=inventory.task_ref or current['status']!='terminal'
            or head['current_native'] is not None):
        raise ValueError('Current inventory belongs to another task or attempt')


def _material_inventory(root: Path, step: int, *, inventory):
    """Consume the current owner's facts while checking owned deliverables."""
    _inventory_identity(root,step,inventory)
    job=inventory.job
    work = workspace(root, step)
    rows, mutable, destinations = [], [], {}
    record=inventory.record
    if inventory.policy is None:
        raise ValueError('Current inventory requires its produced policy')
    from . import worker_delivery
    calls=[]
    if job['role']=='W':
        from . import history
        calls=history.managed_calls(inventory)
    managed_namespaces={call['call_id'] for call in calls}

    def managed_namespace(relative):
        parts=PurePosixPath(relative).parts
        return len(parts)>=2 and parts[0]=='experiments' and parts[1] in managed_namespaces

    if (record/'native-intent.json').exists():
        intent=inventory.native_intent
        if intent.get('author_context_version')==1:
            from . import author_closeout
            proof=intent['author_closeout_science_context']
            author_closeout.validate_science_context(root,job,proof)

    def add(path, relative, *, source_kind='mutable'):
        path = regular(path)
        size = path.stat().st_size
        if source_kind=='mutable':
            if path.resolve()!=path or not path.is_relative_to(work):
                raise ValueError('Node deliverables must remain in their original owned workspace')
            if path.stat().st_nlink != 1:
                raise ValueError(f'Mutable deliverable {relative!r} must not have hard-link aliases')
        elif path.stat().st_mode & 0o777 != 0o400:
            raise ValueError('Managed output has not been sealed by its stopped writer')
        sources = destinations.setdefault(relative, [])
        for index, previous in enumerate(sources):
            if previous[0] != path:continue
            if source_kind == 'managed_frozen' and previous[1] == 'mutable':
                sources[index] = (path, source_kind)
                mutable.remove(path)
            return
        sources.append((path, source_kind))
        if source_kind=='mutable':mutable.append(path)
        if source_kind=='managed_frozen':
            _,call_id,_,name=relative.split('/',3)
            logical=managed_material_path(job,call_id,name)
        else:
            logical=f'inputs/parents/{step:03d}/artifacts/{relative}'
        rows.append(dict(source=str(path),path=logical,size_bytes=size))

    def artifacts(base, prefix='', *, compile_staging=False):
        if not base.exists() and not base.is_symlink():
            return
        if base.is_symlink() or not base.is_dir():
            raise ValueError('Managed outputs must be an original directory')
        for directory, subdirs, files in os.walk(base, followlinks=False):
            for name in subdirs:
                if (Path(directory) / name).is_symlink():
                    raise ValueError('Managed output links are not sealed')
            if compile_staging:
                # Only this reserved managed-compile directory is control staging.
                # Ordinary dotfiles and similarly named directories remain science.
                subdirs[:] = [name for name in subdirs if name != COMPILE_STAGING_DIRECTORY]
            for name in sorted(files):
                path = Path(directory) / name
                add(path, prefix + path.relative_to(base).as_posix())

    def experiments(base, prefix='experiments/'):
        if not base.exists() and not base.is_symlink():
            return
        if base.is_symlink() or not base.is_dir():
            raise ValueError('Experiments must be an original directory')
        for child in sorted(base.iterdir()):
            if child.is_symlink() or not child.is_dir():
                raise ValueError('Experiment nodes must be original directories')
            child_prefix = prefix + child.name + '/'
            artifacts(child / 'artifacts', child_prefix + 'artifacts/')
            for name in ('conclusion.json', 'conclusion.md'):
                path = child / name
                if path.exists() or path.is_symlink():
                    add(path, child_prefix + name)
            experiments(child / 'experiments', child_prefix + 'experiments/')

    artifacts(work / 'artifacts', compile_staging=job['role']=='W')
    experiments(work / 'experiments')
    if job['role']=='W':
        for call in calls:
            if call['status'] not in {'known_success','known_failed'}:continue
            outputs=history.scientific_outputs(inventory,call)
            for item in outputs:
                if item.get('retention')!='archived':raise ValueError('Managed deliverable original unavailable')
                add(root/item['path'],f'experiments/{call["call_id"]}/artifacts/{item["name"]}',source_kind='managed_frozen')
    collisions = [sources for sources in destinations.values() if len(sources) > 1]
    # Inspect every original at each destination, including managed originals
    # hidden behind an author's first entry. The author cannot resolve these.
    if any(sum(kind == 'managed_frozen' for _, kind in sources) > 1 for sources in collisions):
        raise ValueError('Different managed originals share a deliverable path')
    # Only a copy at the original's exact publication path can be redundant.
    # Compare at those collisions after validating every retained original.
    redundant = set()
    sizes = {row['source']: row['size_bytes'] for row in rows}
    for relative, sources in destinations.items():
        managed = [path for path, kind in sources if kind == 'managed_frozen']
        if not managed:continue
        original = managed[0]
        for path, kind in sources:
            if kind != 'mutable' or sizes[str(path)] != sizes[str(original)]:continue
            with path.open('rb') as authored, original.open('rb') as retained:
                while True:
                    block = authored.read(65536)
                    if block != retained.read(65536):break
                    if not block:
                        redundant.add(path)
                        break
        destinations[relative] = [(path, kind) for path, kind in sources if path not in redundant]
    rows = [row for row in rows if Path(row['source']) not in redundant]
    mutable = [path for path in mutable if path not in redundant]
    collisions = [sources for sources in destinations.values() if len(sources) > 1]
    reserved = next((path for relative, sources in destinations.items() if managed_namespace(relative)
        for path, kind in sources if kind=='mutable'),None)
    if reserved is not None:
        from .output_repair import OutputRepairRequired
        diagnostic = (
            'Remove redundant copies; cite retained managed originals directly. '
            'Managed call publication directories belong to their original producers; move distinct authored reports outside them. '
            f'Preserve managed originals/call IDs; no rerun/resubmit. Owned path: {reserved.relative_to(work).as_posix()}')
        raise OutputRepairRequired('deliverable_path_collision', diagnostic)
    if collisions:
        from .output_repair import OutputRepairRequired
        managed = next((sources for sources in collisions if any(kind == 'managed_frozen' for _, kind in sources)), None)
        if managed is not None:
            authored = next(path for path, kind in managed if kind == 'mutable')
            diagnostic = (
                'Remove redundant copies; cite retained managed originals directly. Put distinct authored content at a separate path. '
                f'Preserve managed originals/call IDs; no rerun/resubmit. Owned path: {authored.relative_to(work).as_posix()}')
        else:
            paths = '; '.join(path.relative_to(work).as_posix() for path, _ in collisions[0])
            diagnostic = ('Separate owned deliverables at different publication paths; preserve distinct content. '
                f'No new work/rerun/resubmit. Owned paths: {paths}')
        raise OutputRepairRequired('deliverable_path_collision', diagnostic)
    inventory.redundant_materials = sorted(redundant)
    return sorted(rows, key=lambda row: row['path']), mutable


def collect_materials(root: Path, step: int, *, inventory):
    """Seal this stopped node's validated deliverables at their original paths."""
    rows, mutable = inventory.materials, inventory.mutable_materials
    # Inventory, budgets and all original bindings must be valid before the
    # first permission change. IO failures in the sealing pass can still leave
    # partially changed modes; this is not a filesystem transaction.
    for path in mutable:
        if path.stat().st_mode & 0o777 != 0o400:path.chmod(0o400)
    for path in inventory.redundant_materials:
        try:path.unlink(missing_ok=True)
        except OSError:pass  # The retained original already owns publication.
    return rows


def global_materials(root: Path):
    """Frozen original context shared by all nodes through read-only aliases."""
    return _global_materials(root, base=settings(root))


def _global_materials(root, *, base):
    """Check original material locations using the already loaded root base."""
    rows = base['global_materials']
    for row in rows:
        source = regular(root / row['source'])
        if source.stat().st_size != row['size_bytes']:
            raise ValueError('Frozen global context changed')
    return rows


def delivery_catalogue(work, job, *, publish):
    """Derive the public catalogue from this branch's bound candidates."""
    from . import candidate_refs
    sources = job.get('delivery_sources') or {}
    if not sources.get('catalogue'):
        return
    path = work / 'inputs/delivery-candidates.json'
    catalogue = candidate_refs.public_fields(dict(items=sources['items'],
        omitted_count=sources['omitted_count']), candidate_refs.for_job(job))
    if publish and not os.path.lexists(path):
        write(path, catalogue)
        path.chmod(0o400)
    elif read(regular(path)) != catalogue:
        raise ValueError('Frozen candidate catalogue changed')


def _bind_original(source: Path, destination: Path, *, root, size_bytes,
                   source_kind, context=None, policy=None):
    """Publish/reuse a controller-owned slot for the exact logical original.

    The surrounding job/call owns the source/destination binding. File size is a
    declared bound, not a content identity. Existing managed sources still require
    exact inode aliases; existing mutable snapshots retain their first freeze.
    """
    from . import shared_originals
    source, destination, root = Path(source), Path(destination), Path(root)
    if source_kind not in {'mutable','managed_frozen'}:
        raise ValueError('Explicit mutable or managed_frozen source kind required')
    if not destination.absolute().is_relative_to(root.absolute()):
        raise ValueError('Original slot escaped its exact instance root')
    if destination.exists() or destination.is_symlink():
        shared_originals._path(destination)
        shared_originals._file(destination,size_bytes,frozen=True)
        if source_kind == 'managed_frozen' and not source.samefile(destination):
            raise ValueError('Existing original alias changed its exact inode')
        return destination
    frozen = shared_originals.retain(root,source,size_bytes=size_bytes,
        source_kind=source_kind,context=context,policy=policy)
    shared_originals.link(frozen,destination,size_bytes=size_bytes,
        root=root,context=context,policy=policy)
    return destination


def _selected_project_code(root, job):
    """Resolve only explicitly selected scientific objects to exact original code."""
    from . import execution_inputs, experiments as e, history, originals
    candidates={}
    for selected in job.get('selected_inputs',[]):
        material=selected['material']
        origin=execution_inputs._producer(root,material,controls_only=True)
        step=origin['producer_step'];owner=originals.node(root,step)
        parent=originals.source_job(owner)
        if parent.get('project')!=job['project']:
            raise ValueError('Selected code belongs to another frozen project')
        seal=read(originals.source_record(owner,'result-identity.json'))
        compiled=[item for item in seal.get('compiled_implementations',[]) if item['material']==material]
        version=None;call_id=None;kind=None
        if len(compiled)>1:raise ValueError('Selected project compiler is ambiguous')
        if compiled:
            item=compiled[0]
            value=execution_inputs.verify_compilation(root,item['compiler'],material=material,
                client_binding=item.get('client_binding'),source=owner if owner.inherited else None,controls_only=True)
            if 'code_version' in value:
                version=value['code_version'];kind='compiler'
                call_id=execution_inputs._compiler_call_id(Path(owner.original_root),step,item['compiler'])
        else:
            parts=originals.managed_material_parts(material['path'])
            if parts is None or parts[0]!=step or seal.get('observations') is None:continue
            _,call_id,name=parts
            observed=history.validate_observation_original(owner,parent,seal,controls_only=True)
            matches=[row for row in observed.get('managed_calls',[]) if row['call_id']==call_id
                and len([item for item in row.get('outputs',[]) if item['name']==name
                    and item['size_bytes']==material['size_bytes']])==1]
            if len(matches)!=1:continue
            proof=matches[0]['accepted']
            accepted=read(originals.resolve_ref(owner,dict(proof,path=proof['snapshot'])))
            if 'code_version' in accepted:
                interface=accepted['interface']
                config=dict(interface['config_record'],execution_interface=interface)
                e._code_version_binding(config,accepted,source=owner)
                version=accepted['code_version'];kind='run'
        if version is None:continue
        binding=dict(source='selected_commit',kind=kind,step=step,call_id=call_id,
            original_job=originals.original_ref(owner,f'jobs/{step:03d}.json'),code_version=dict(version))
        holder=owner.storage_root.parents[1] if owner.inherited else owner.storage_root
        key=json.dumps(binding,sort_keys=True)
        candidates[key]=(holder,binding)
    if len(candidates)==1:return next(iter(candidates.values()))
    return None,dict(source='frozen_base',reason='No unique exact code version is bound by selected scientific inputs.')


@contextmanager
def _project_seed_export(holder, binding, *, project, context):
    """Release only an exact export first created for this seed's reads."""
    if holder is None:
        yield None
        return
    from . import code_versions, project_layout, storage_policy as storage
    version=binding['code_version'];step=binding['step'];call=binding['call_id']
    paths=code_versions.verify(holder,step=step,call_id=call,code_version=version,context=context)
    project_layout.validate_code(project,version,purpose=binding['kind'],paths=paths)
    exact=code_versions._private(holder,step,call,create=False,context=context).export
    existed=exact.exists() or exact.is_symlink()
    export=code_versions.materialize(holder,step=step,call_id=call,code_version=version,context=context)
    try:yield export
    finally:
        if not existed:
            code_versions.cleanup_export(holder,step=step,call_id=call,context=storage.Deadline(65))


def _seed_project_code(root, job, work, *, context):
    """Publish one bounded writable draft; an existing draft always wins."""
    from . import code_versions, project_layout, storage_policy as storage
    project=job['project'];layout=project_layout.code_roots(project,work);target=layout['root']
    if target.exists() or target.is_symlink():
        _,anchors=code_versions._directory(target)
        for row in layout['editable']:
            directory=target
            for component in Path(row['relative']).parts:
                directory=directory/component
                code_versions._mkdir(directory,anchors)
        return dict(source='existing_draft')
    policy=code_versions._limits(None)
    holder,binding=_selected_project_code(root,job)
    with _project_seed_export(holder,binding,project=project,context=context) as export:
        if holder is not None:
            version=binding['code_version']
            observed=code_versions._scan(export,version['entry'],'directory',policy,context)
            records=[dict(relative=name,source=export/name,signature=signature)
                for name,signature in observed[0].items()]
        else:
            records=project_layout.seed_files(project,context=context)
        directories=project_layout.seed_directories(project,records,context=context)
        actual=storage.Inventory(policy,context=context)
        stage=Path(tempfile.mkdtemp(prefix='.project-seed-',dir=work));created=[];created_directories=[]
        try:
            _,stage_anchors=code_versions._directory(stage)
            for name in sorted(directories,key=lambda name:(len(Path(name).parts),name)):
                code_versions._mkdir(stage/name,stage_anchors)
                created_directories.append(stage/name)
            for row in records:
                code_versions._unchanged(stage_anchors)
                if holder is not None:
                    code_versions._source_parents(export,row['relative'],observed[1])
                else:project_layout._unchanged(row['ancestors'])
                raw=code_versions._read_file(row['source'],row['signature'],actual)
                destination=stage/row['relative']
                with destination.open('xb') as stream:
                    created.append(destination);stream.write(raw)
                    os.fchmod(stream.fileno(),0o755 if row['signature'][2]&0o111 else 0o644)
            if holder is not None:
                if code_versions._scan(export,version['entry'],'directory',policy,context)!=observed:
                    raise ValueError('Selected original code changed during draft seed')
            else:
                for row in records:
                    project_layout._unchanged(row['ancestors'])
                    if code_versions._signature(row['source'].lstat())!=row['signature']:
                        raise ValueError('Frozen base editable code changed during draft seed')
            if target.exists() or target.is_symlink():raise ValueError('Current project draft appeared during seed')
            code_versions._unchanged(stage_anchors)
            stage.rename(target)
            return binding
        finally:
            if stage.exists():
                for path in reversed(created):path.unlink()
                for directory in reversed(created_directories):directory.rmdir()
                stage.rmdir()


@owner_effect
def build_job(root: Path, step: int, role: str, parents: list[int], instruction='', evidence_return=None,
              correction_request=None, author_correction=None, *, purpose=None, source_cutoff=None, delivery_sources=None, engineering_repair=None, final_report=None, supervision_request=None, stopped_candidates=None):
    if role not in ROLE_INSTRUCTIONS or type(step) is not int or step < 1:
        raise ValueError('Invalid scientific node')
    if len(parents) != len(set(parents)) or any(type(p) is not int or not 0 < p < step for p in parents):
        raise ValueError('Parents must be exact distinct preceding nodes')
    if supervision_request is not None and (role!='A' or purpose not in {None,'worker_consultation'}
            or final_report is not None or author_correction is not None or correction_request is not None
            or engineering_repair is not None):
        raise ValueError('Direction supervision requires an ordinary A assessment')
    from .protocol import require_current_base
    base = settings(root)
    require_current_base(root, base=base)
    if supervision_request is not None and evidence_return is not None and not (
            role=='A' and isinstance(evidence_return,dict) and evidence_return.get('role')=='W'):
        raise ValueError('Direction supervision requires an ordinary A assessment or its exact W consultation')
    from . import accepted_prefix, accepted_budget, budget, user_guidance
    accepted_prefix.reconcile(root)
    with budget._ledger_writer_from_base(root, base=base):
        acceptance = accepted_budget.job_acceptance_facts(root, step, base=base)
        retained = (read_accepted_task(root, step, head=acceptance['state'])['job']
            if acceptance['prior'] is not None else None)
        if retained is not None:
            current = user_guidance.load_binding_facts(root, retained=retained)[0]
            accepted_budget.accept_job_from_facts(root,step,retained,facts=acceptance,
                guidance_current=current)
    if retained is not None:
        from . import handoff_state
        from .protocol import require_job_format
        require_job_format(retained)
        retained=handoff_state.material_inputs(Path(root),retained,sources={},base=base,source=None)
        requested=dict(role=role,instruction=instruction,evidence_return=evidence_return,
            correction_request=correction_request,author_correction=author_correction)
        expected_purpose=('formal_review' if (evidence_return or {}).get('kind')=='formal_review' else
            'worker_consultation' if (evidence_return or {}).get('role')=='W' else purpose)
        # Formal review is routed from its selected producer; the review task
        # exposes the subject alone and has no direct parent conclusions.
        parent_steps=([retained['selected_inputs'][0]['origin_step']] if retained.get('formal_review')
            else [int(Path(ref['path']).parts[2]) for ref in retained['direct_refs']])
        if (any(retained.get(key)!=value for key,value in requested.items())
                or parent_steps!=parents
                or retained.get('purpose')!=expected_purpose or retained.get('source_cutoff')!=source_cutoff
                or retained.get('delivery_sources')!=delivery_sources
                or engineering_repair is not None and retained.get('engineering_repair')!=engineering_repair
                or supervision_request is not None and retained.get('supervision_request')!=supervision_request
                or retained.get('final_report')!=final_report
                or retained.get('stopped_candidates')!=stopped_candidates):
            raise ValueError('Frozen scientific task changed')
        return retained
    from . import handoff_state
    handoff_state.begin_job(root,step)
    from . import budget
    from . import accepted_budget
    head = accepted_budget.load(root, base=base)
    events, _ = budget._events_from_state(head)
    if budget.final_a_barrier(root, before_step=step, events=events) is not None:
        raise ValueError('Final A return permits no further scientific task')
    phase = budget.closeout_state(root, events=events)['begin']
    if phase is not None and phase['mode'] == 'final' and step >= phase['first_step'] and (
            role != 'A' or step != phase['first_step'] or purpose != 'closeout' and final_report is None):
        raise ValueError('FINAL permits only its explicit final A assignment')
    if final_report is not None:
        budget.validate_final_report_inputs(root, dict(step=step, role=role, purpose=purpose,
            final_only=phase is not None and phase['mode'] == 'final' and step == phase['first_step'],
            final_report=final_report, direct_refs=[dict(path=f'inputs/parents/{parent:03d}/conclusion.json') for parent in parents]))
    if stopped_candidates is not None:
        from . import stopped_candidates as stopped_sources
        stopped_sources.validate(root,stopped_candidates)
        stopped = (phase or {}).get('stopped_original')
        if (role!='A' or purpose!='closeout' or phase is None or phase['mode']!='final'
                or step!=phase['first_step'] or stopped is None
                or stopped_candidates['source_step']!=stopped['step']
                or dict(path=stopped_candidates['job_ref']['path'])!=stopped['job_ref']):
            raise ValueError('Stopped candidates require their exact protected final boundary')
    consultation=(evidence_return or {}).get('role')=='W'
    if supervision_request is not None:
        supervision_request=supervision_binding(supervision_request,step=step,
            supervision_policy_version=(base.get('supervision_policy') or {}).get('version'),
            supervision_budget_basis=base.get('supervision_budget_basis'))
        if supervision_request.get('policy_version')==4:
            from . import supervision
            tokens=head['usage']['input_tokens']+head['usage']['output_tokens']
            observed=dict(observed_tokens=tokens,unknown_step_count=head['usage']['unknown_count'])
            limits=budget._snapshot(root,base,events)
            admission_facts=budget.supervision_budget_facts(base['supervision_budget_basis'],observed,limits)
            supervision.validate_adaptive_request(head['search'],supervision_request,job=dict(step=step),
                budget_facts=admission_facts,source_w=head['search'].get('last_w'),admission=True)
            if supervision_request['budget_scope']['tokens']!=tokens:
                raise ValueError('Adaptive reflection changed its accepted original token scope')
            if supervision_request['automatic'] and (not supervision.due(head['search'],
                    budget_facts=supervision_request['budget_scope'])['automatic_allowed']
                    or not supervision.due(head['search'],budget_facts=admission_facts)['automatic_allowed']):
                raise ValueError('Automatic adaptive reflection is not eligible at its original scope')
    if consultation:
        if (purpose not in {None,'worker_consultation'} or role not in {'H','A','E'}
                or set(evidence_return)!={'role','step'} or type(evidence_return.get('step')) is not int
                or evidence_return['step'] not in parents or not 0<evidence_return['step']<step
                or source_cutoff is not None or delivery_sources is not None or final_report is not None
                or engineering_repair is not None or correction_request is not None or author_correction is not None
                or supervision_request is not None and supervision_request.get('final')):
            raise ValueError('Worker consultation requires its exact preceding W requester')
        purpose='worker_consultation'
    if purpose is not None and not consultation:
        from . import budget
        begin=phase
        if (purpose!='closeout' or role not in {'A','W'} or role=='W' and engineering_repair is None or begin is None or begin['mode'] not in {'model','final'}
                or begin['mode']=='final' and (role!='A' or step!=begin['first_step'])
                or source_cutoff!=begin['source_cutoff'] or step<begin['first_step'] or delivery_sources is None):
            raise ValueError('Closeout task requires its immutable configured boundary')
    elif source_cutoff is not None or delivery_sources is not None:
        raise ValueError('Ordinary task cannot select a noncontiguous science prefix')
    from . import engineering
    if role=='W' and engineering_repair is None and parents:
        engineering_repair=engineering.request(root,max(parents))
    if engineering_repair is not None:
        if role!='W':raise ValueError('Engineering repair requires a new exact Worker task')
        engineering.admit(root,engineering_repair,step)
    from . import configuration_updates
    revision, policy, head = configuration_updates.bind_new_job_facts(root, step, base=base)
    from .protocol import require_settings_format
    require_settings_format(policy)
    events, _ = budget._events_from_state(head)
    protocol=CURRENT
    selection_protocol=1
    audit_projection_version=1 if policy.get('candidate_audit_policy') else 0
    review_binding=None
    if (evidence_return or {}).get('kind')=='formal_review':
        from . import formal_review
        if role!='A':raise ValueError('Formal review requires its native A node')
        review_binding=formal_review.input_binding(root,evidence_return['request'])
        if parents != [review_binding['selected'][0]['origin_step']]:
            raise ValueError('Formal review route differs from its selected producer')
        audit_projection_version=0
    work = workspace(root, step)
    work.mkdir(parents=True, exist_ok=True)
    if (work/'inputs').is_symlink() or (work/'inputs').resolve()!=(work/'inputs').absolute():
        raise ValueError('Scientific inputs must remain in their original owned workspace')
    (work / 'work').mkdir(exist_ok=True)
    (work / 'artifacts').mkdir(exist_ok=True)
    globals_ = _global_materials(root, base=base)
    from . import storage_policy as storage
    input_inventory=storage.Inventory(policy.get('storage_policy'),
        context=storage.Deadline(65 if policy['max_seconds'] is None else policy['max_seconds']))
    update_texts=[]
    inline_remaining=min(4096,max(0,24*1024-len(policy['objective'].encode('utf-8'))))
    for item in globals_:
        size=(root/item['source']).stat().st_size
        input_inventory.entry();input_inventory.file(size)
        from . import originals
        source=originals.resolve_root_ref(root, dict(item, path=item['source']))
        if (review_binding is None and item['path'].startswith('inputs/global/updates/')
                and item['path'].endswith('.md') and size<=inline_remaining):
            # This owner already accepted the exact frozen material above.
            # Freeze its small public text once; renderers use this value only.
            try:
                with source.open('rb') as stream:raw=stream.read(size+1)
                text=raw.decode('utf-8')
            except (OSError,UnicodeError):continue
            if len(raw)!=size:continue
            entry=dict(path=item['path'],text=text)
            cost=len(json.dumps(entry,ensure_ascii=False).encode('utf-8'))+2
            if cost>inline_remaining:continue
            update_texts.append(entry);inline_remaining-=cost
    refs, materials, entry_points, selected = [], [], [], []
    parent_sources=[]
    parent_facts,parent_members,parent_views,material_paths={},{},{},{}
    if review_binding is not None:
        parent_facts.update(review_binding['material_sources'])
        materials=review_binding['materials'];selected=review_binding['selected']
    relay_predecessor = None
    if review_binding is None and step - 1 in parents:
        predecessor = _load_parent_source(root, step - 1, base=base, head=head,
            sources=parent_facts, members=parent_members, prefix=head['prefix'])
        if 'relayed_material_refs' in predecessor['seal']:
            relay_predecessor = step - 1
    for parent in ([] if review_binding is not None else parents):
        facts=_load_parent_source(root,parent,base=base,head=head,sources=parent_facts,members=parent_members,
            prefix=head['prefix'],resolve_choices=True)
        parent_source=handoff_state.source_from_facts(facts)
        parent_sources.append(parent_source)
        # Pass the author's science, not the controller envelope and its parent
        # references. Historical lineage remains in the host-owned node tree.
        ref = dict(path=f'inputs/parents/{parent:03d}/conclusion.json', size_bytes=facts['seal']['raw_ref']['size_bytes'])
        (work / Path(ref['path']).parent / 'artifacts').mkdir(parents=True,exist_ok=True)
        refs.append(ref)
        from . import originals
        parent_seal = parent_source[2]
        if relay_predecessor is not None and parent != relay_predecessor:
            continue  # Older conclusions stay visible; the accepted relay owns current materials.
        for material in parent_seal['materials']:
            material_paths[material['path']]=originals.bound_material_path(root,material,
                source=facts['owner'],seal=parent_seal)
        materials.extend(_public_materials(parent_seal['materials']))
        entry_points.extend(parent_seal.get('entry_points', []))
        # Reuse is an instruction to the immediate next node, not persistent
        # baggage on a retained H ancestor in every later scientific cycle.
        if parent == step - 1:
            selected.extend(handoff_state.selected_materials(root,parent_seal,sources=parent_facts,
                base=base,source=facts['owner']))
            if 'relayed_material_refs' in parent_seal:
                materials.extend(handoff_state.relayed_materials(root,parent_seal,sources=parent_facts,
                    base=base,source=facts['owner']))
    if consultation:
        requester=parent_facts[evidence_return['step']]
        _validate_worker_consultation(dict(step=step,role=role,direct_refs=refs,evidence_return=evidence_return,
            consultation_question=requester['payload'].get('consultation_question')),requester)
    delivery_review.validate_parent(dict(step=step,role=role,evidence_return=evidence_return,
        purpose=purpose,
        author_correction=author_correction,correction_request=correction_request,engineering_repair=engineering_repair),parent_facts)
    unique = {}
    for item in [*materials, *[row['material'] for row in selected]]:
        if item['path'] in unique and unique[item['path']] != item:
            raise ValueError('Selected input paths conflict')
        unique[item['path']] = item
    materials = list(unique.values())
    reused = {}
    for row in selected:
        reused.setdefault(row['material']['path'], row)
    selected = list(reused.values())
    for item in materials:
        input_inventory.entry();input_inventory.file(item['size_bytes'])
        from . import originals
        if item['path'] in material_paths:
            continue
        if review_binding is not None and item in review_binding.get('compiler_scientific_materials',[]):
            material_paths[item['path']]=originals.material_path(root,item)
            continue
        origin=int(Path(item['path']).parts[2])
        if origin not in parent_facts:
            parent_facts[origin]=handoff_state.sealed_facts(root,origin,base=base)
        producer=parent_facts[origin]
        material_paths[item['path']]=originals.bound_material_path(root,item,
            source=producer['owner'],seal=producer['seal'])
    # No recursive parent expansion; per-file identities stay in host storage.
    job = dict(step=step, role=role, goal_text=policy['objective'], public_root=policy['public_root'],
               instruction=instruction, direct_refs=refs, direct_materials=materials, direct_entry_points=entry_points, global_materials=globals_,
               evidence_return=evidence_return, **(dict(selected_inputs=selected) if selected else {}),
               handoff_protocol=protocol)
    if review_binding is None:
        job['task_view_version']=TASK_VIEW_VERSION
    if update_texts:job['global_update_texts']=update_texts
    job['managed_output_view']=1
    if consultation:
        job['purpose']='worker_consultation'
        if role=='H':
            # Existing jobs return above with their original wider frozen schema.
            job['worker_consultation_action']='wait'
        job['consultation_question']=parent_facts[evidence_return['step']]['payload']['consultation_question']
    if policy.get('project') is not None:
        job['project'] = json.loads(json.dumps(policy['project']))
        # Rebuilding a frozen task must not depend on the current reader's OS.
        if sys.platform == 'darwin' and review_binding is None:
            job['project_view'] = 'macos_links_v1'
    if role=='W' and job.get('project') is not None:
        job['project_code_seed']=_seed_project_code(root,job,work,context=input_inventory.context)
    if revision is not None:
        job['configuration_revision'] = revision
    from . import delivery
    job['configured_delivery'] = delivery.public_configuration(policy.get('delivery_policy'))
    if stopped_candidates is not None:
        job['stopped_candidates']=stopped_candidates
    if final_report is not None:
        job['final_report'] = final_report
        if phase is not None:
            job['closeout_begin'] = dict(seq=phase['seq'],
                record=record_ref(root / 'control-ledger' / f'{phase["seq"]:06d}.json'))
    resumed = budget.normal_resume(root,step,events=events)
    if resumed is not None and purpose is None and final_report is None:
        job['normal_resume'] = budget._event_ref(root,resumed)
    if (purpose == 'closeout' and begin['mode'] == 'final' or final_report is not None):
        job['final_only'] = True
    if policy.get('formal_review_policy') is not None:
        from . import formal_review
        job['formal_review_version']=1
        formal_review.bind_job(root,job,binding=review_binding,settings=policy)
    from . import profiles, skill_supply
    skill_binding = skill_supply.binding(policy, job)
    if skill_binding is not None:
        job['skill_binding'] = skill_binding
    if policy.get('role_profiles') is not None:
        job['native_profile'] = profiles.selected(policy, role)
    if policy.get('role_backends') is not None:
        job['native_backend'] = profiles.selected_backend(policy, role)
    if 'subagents' in (policy.get('role_profiles') or {}).get(role,{}):
        job['native_subagents']=policy['role_profiles'][role]['subagents']
        profiles.native_subagents(policy,job)
    if policy.get('experiment_mode') is not None:
        job['experiment_mode'] = policy['experiment_mode']
    if policy.get('execution_config') is not None:
        job['execution_config_record']=policy['execution_config']
    if ((policy.get('delivery_review_policy') or {}).get('worker_delivery_owner') is True):
        job['worker_delivery_owner']=True
    if ((policy.get('delivery_review_policy') or {}).get('worker_review_consultation') is False):
        job['worker_review_consultation']=False
    advice = policy.get('role_guidance', {}).get(role)
    if advice is not None:
        job['role_guidance'] = advice
    from . import guidance
    job['native_role_instruction'] = (advice if advice is not None else
                                      guidance.role_instruction(job))
    if audit_projection_version == 1:
        job['audit_projection_version'] = 1
    job['selection_protocol'] = selection_protocol
    if engineering_repair is not None:
        job['engineering_repair']=engineering_repair
        engineering.bind_inputs(root,job)
    if purpose is not None and not consultation:
        job.update(purpose=purpose, source_cutoff=source_cutoff, delivery_sources=delivery_sources,
                   closeout_begin=dict(seq=begin['seq'], record=record_ref(root / 'control-ledger' / f'{begin["seq"]:06d}.json')))
        if role=='A' and policy.get('selection_policy') is not None:
            from . import shortlist
            mark = shortlist.marker(root,step)
            if mark is not None:
                job['selection'] = mark
    previous = parent_facts[step-1]['seal'] if step - 1 in parents and review_binding is None else {}
    job['input_selection_status'] = previous.get('control_outcome', {}).get('selection_status', 'applied')
    job['control_diagnostics'] = previous.get('control_outcome', {}).get('diagnostics', [])
    if role=='W':job['worker_fragment_policy']=policy.get('worker_fragment_policy')
    if author_correction is not None:
        job['author_correction'] = author_correction
    if role == 'A' and step - 1 in parents and review_binding is None:
        from . import candidate_audit
        receipt = candidate_audit.receipt_ref(root, step - 1)
        if receipt is not None:
            job['candidate_audit'] = receipt
    state = None
    from . import history
    # The closeout source cutoff freezes exploration and delivery inputs. Its
    # later accepted A/W contributions still belong to the current branch and
    # must remain visible to the next closeout author through that same prefix.
    history_cutoff = (final_report['source_cutoff'] if final_report else
        None if purpose=='closeout' else source_cutoff)
    extra_steps = [parent for parent in parents if history_cutoff is not None and parent > history_cutoff]
    from . import lineage
    if review_binding is not None:
        job['history']=review_binding['history'];options=[]
    else:
        job['history'],state=lineage.bind_from_facts(root,step,role,protocol,base=base,head=head,policy=policy,
            source_cutoff=history_cutoff,extra_steps=extra_steps,selection_protocol=selection_protocol,
            audit_projection_version=audit_projection_version,adjacent_audit=job.get('candidate_audit'),
            worker_view_version=1,assessment_job=job if role=='A' else None,source_rows=parent_sources)
        options = []
    if stopped_candidates is not None:
        from . import stopped_candidates as stopped_sources
        for item in stopped_sources.inputs(stopped_candidates):
            if any(row['path']==item['path'] for row in job['history']['inputs']):
                raise ValueError('Stopped experiment input collides with frozen history')
            input_inventory.entry();input_inventory.file(item['size_bytes'])
            job['history']['inputs'].append(item)
        mapping=job['history'].get('candidate_references',{})
        for row in stopped_candidates['candidates']:
            if row['candidate_id'] in mapping or row['reference'] in mapping.values():
                raise ValueError('Stopped candidate identity collides with accepted history')
    if correction_request is None:
        handoff = _load_assessment_handoff(root,job,base=base,head=head,sources=parent_facts,
            members=parent_members,policy=policy)
        if handoff is not None:
            job['assessment_handoff'] = handoff
            original = _assessment_original(handoff,sources=parent_facts)
            if original is not None:
                bound = [row for row in job['history']['inputs'] if row['path'] == original['path']]
                if not bound:
                    input_inventory.entry(); input_inventory.file(original['size_bytes'])
                    job['history']['inputs'].append(original)
                elif bound != [original]:
                    raise ValueError('Assessment original differs from its exact producer')
    prior = job.get('assessment_handoff', {}).get('previous_a')
    if prior is not None:
        producer=parent_facts[prior['step']]
        seal = producer['seal']
        selected_materials=[row for row in seal['materials'] if row['path'] in prior['materials']]
        for material in selected_materials:
            if material['path'] not in material_paths:
                material_paths[material['path']]=originals.bound_material_path(root,material,
                    source=producer['owner'],seal=seal)
        for material in _public_materials(selected_materials):
            bound = [row for row in job['direct_materials'] if row['path'] == material['path']]
            if bound and bound != [material]:
                raise ValueError('Assessment material conflicts with its exact producer')
            if not bound:
                input_inventory.entry(); input_inventory.file(material['size_bytes'])
                job['direct_materials'].append(material)
    if review_binding is None:
        options = _material_options(job['direct_materials'], sources=parent_facts)
    from . import candidate_refs
    job['direct_originals']=refs
    job['direct_refs']=[]
    for original in refs:
        parent=int(Path(original['path']).parts[2]);facts=parent_facts[parent]
        source=facts['raw_path']
        if source.stat().st_size!=original['size_bytes']:raise ValueError('Direct producer original changed')
        reported,public=_parent_public(job,original,source=facts)
        original_path=str(Path(original['path']).parent/'scientific-original.json')
        # A logical raw link resolves to the sealed parent original.
        if public!=reported and not any(row['path']==original_path for row in job['history']['inputs']):
            job['history']['inputs'].append(dict(path=original_path,source=str(source),
                size_bytes=original['size_bytes'],kind='scientific_original'))
        target=work/original['path']
        if target.exists():
            if read_scientific_output(regular(target))!=public:raise ValueError('Frozen parent scientific view changed')
        elif public!=facts['payload']:
            write(target,public);target.chmod(0o400)
        if source.stat().st_size!=original['size_bytes']:raise ValueError('Direct producer original changed')
        job['direct_refs'].append(dict(path=original['path'],
            size_bytes=target.stat().st_size if target.exists() else original['size_bytes']))
        parent_views[parent]=dict(facts=facts,member=parent_members[parent],public=public)
    job['implementation_options'] = options[:16]
    job['implementation_options_omitted_count'] = max(0, len(options) - 16)
    if review_binding is None:
        job['history']['view']['implementation_options'] = [dict(id=row['id'],
            label=row['label'].encode()[:80].decode('utf-8',errors='ignore'), path=row['path']) for row in options[:2]]
        job['history']['view']['implementation_options_omitted_count'] = max(0,len(options)-2)
        lineage.bounded_brief(job['history']['view'])
    if (purpose is None or consultation and role=='H') and not job.get('formal_review') and final_report is None and engineering_repair is None and policy.get('search_policy') is not None:
        from . import search
        job['search'] = search.bind(root, step, role, protocol, state=state, unified=True,
            job=job,parent_jobs={number:facts['job'] for number,facts in parent_facts.items()})
    if role == 'A' and purpose is None and (review_binding is None) and (final_report is None) and (policy.get('selection_policy') is not None):
        from . import shortlist
        job['selection']=shortlist.bind_normal(root,job)
    if role == 'W' and job.get('search') is not None and (policy.get('candidate_nomination_policy') is not None):
        job['candidate_nomination_policy']=policy['candidate_nomination_policy']
        if (job['search'].get('focus') or {}).get('action')=='screen':
            job['candidate_nomination_mechanisms']=[dict(mechanism_ref=ref,status=item['status'])
                for ref,item in state['mechanisms'].items()]
        else:
            job['candidate_nomination_mechanisms']=[dict(mechanism_ref=row['mechanism_ref'],status=row['status'])
                for row in (job['search'].get('breadth') or {}).get('mechanisms',[])]
    if supervision_request is not None:job['supervision_request']=supervision_request
    job['scientific_response_fields']=response_fields(job,policy)
    if role=='W':
        from . import guidance
        action='validate' if delivery_review.scope(job)=='delivery_correction' else ((job.get('search') or {}).get('focus') or {}).get('action')
        if action in guidance.WORK_UNITS:job['scientific_work_unit']=guidance.WORK_UNITS[action]
    if correction_request is not None:
        job['correction_request'] = correction_request
        from . import correction
        correction.validate_job(root, job)
    if (policy.get('delivery_review_policy') or {}).get('rework_enabled') is True:
        job['delivery_review_state']=delivery_review.freeze_state(job,sources=parent_facts,
            selected=policy['delivery_review_policy'],
            limits=budget._snapshot(root,base,events) if delivery_review.scope(job)=='delivery_review' else None)
    from . import continuation
    worker_continuation=continuation.consultation_binding(root,job,parents=parent_facts)
    if worker_continuation is not None:
        job['worker_continuation']=worker_continuation
        delivery_context=continuation.delivery_context_from_facts(job,parents=parent_facts)
        if delivery_context is not None:
            job['delivery_context']=delivery_context
    delivery_review.validate_state_parent(job,sources=parent_facts,
        selected=policy.get('delivery_review_policy'),first_publication=True)
    if purpose == 'closeout':
        delivery_catalogue(work, job, publish=True)
    if role == 'A' and purpose != 'worker_consultation' and (job.get('formal_review_version') == 1) and (not job.get('formal_review')):
        from . import formal_review
        job['formal_review_choices']=formal_review.choice_constraints(root,job,
            None)
    from . import material_references
    scientific = review_binding.get('compiler_scientific_materials', []) if review_binding is not None else []
    job['material_refs'] = material_references.references(
        [row for row in job['direct_materials'] if row not in scientific], sources=parent_facts)
    if review_binding is None:
        job['direct_materials'] = material_references.materials(job['material_refs'], sources=parent_facts)
    if 'selected_inputs' in job:
        job['selected_inputs'] = material_references.bind_selected(job['selected_inputs'], sources=parent_facts)
    from . import qualification
    inputs=qualification.input_facts(root,job,base=base,head=head,sources=parent_facts,
        material_paths=material_paths,review_binding=review_binding)
    job['source_provenance'],document=qualification.bind_inputs_from_facts(root,job,facts=inputs)
    job['source_restrictions']=qualification.status_from_facts(job,document,facts=inputs)
    from . import execution_authority
    authority_facts=execution_authority.job_facts(root,job,base=base,policy=policy,sources=parent_facts)
    execution_authority.bind_job(root,job,facts=authority_facts)
    if policy.get('correction_policy') is not None:
        from . import correction
        job['control_cut'] = dict(correction_events=correction.freeze_prefix(root))
    if role == 'W' and 'experiment_mode' in job:
        from . import managed_wait
        job['managed_execution_wait'] = managed_wait.capability(root,job)
    from . import user_guidance
    if role=='W' and (response_options(job)['worker_evidence_consultation']):
        job['optional_worker_summary']=True
    review_phase = (_load_delivery_review_phase(root, job, base=base,
        sources=dict(parent_facts), members=dict(parent_members))
        if delivery_review.scope(job) == 'delivery_review' else None)
    job['role_purpose_instruction']=guidance.role_contract(job, review_phase=review_phase)
    from .protocol import require_job_format
    require_job_format(job)
    with user_guidance.binding_facts_from_base(root,step,role,None,base=base,sources=parent_facts) as (statements,guidance_current,binding_head):
        if statements:
            job['user_guidance'] = statements
        acceptance=accepted_budget.job_acceptance_from_head(step,head=binding_head)
        def publish_schema(path, value):
            from . import shared_originals
            payload=(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode('utf-8')
            original=shared_originals.publish_bytes(root,payload,policy=policy.get('storage_policy'),context=input_inventory.context)
            shared_originals.link(original,path,size_bytes=len(payload),root=root,
                policy=policy.get('storage_policy'),context=input_inventory.context)
        head=publish_task(root,job,
            science_task=_science_view(job,root,parent_sources=parent_views,policy=policy,material_sources=parent_facts,
                qualified_materials=authority_facts['qualified_materials'],review_binding=review_binding,
                execution_fact_view=job['history'].get('execution_facts')),
            result_schema=result_schema(role,protocol,'selection' in job,**response_options(job)),
            facts=acceptance,guidance_current=guidance_current,schema_publisher=publish_schema)
    skill_supply.project(root, policy, job)
    return job


def _native_output_identity(root, step, intent, outcome, *, source=None, job=None):
    from . import budget
    if source is None:
        if job is None:job = read(regular(Path(root) / 'jobs' / f'{step:03d}.json'))
        budget.validate_final_a_receipt(root, job, intent, outcome)
    return outcome.get('raw_ref')


def _final_a_seal(native_record, outcome):
    if outcome.get('final_a_completion') is None:
        return None
    return dict(native_outcome_ref=record_ref(regular(native_record / 'native-outcome.json')),
                usage_ref=record_ref(regular(native_record / 'usage.json')) if (native_record / 'usage.json').exists() else None)


def _projection_bytes(value):
    return (json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode('utf-8')


def _candidate_reference_version(seal):
    version=seal.get('candidate_reference_version')
    digest=seal.get('result_sha256')
    if not any(field in seal for field in ('candidate_reference_version','result_sha256','raw_sha256')):return None
    if (type(version) is not int or version!=2 or not isinstance(digest,str)
            or re.fullmatch('[0-9a-f]{64}',digest) is None
            or 'raw_sha256' in seal and (not isinstance(seal['raw_sha256'],str)
                or re.fullmatch('[0-9a-f]{64}',seal['raw_sha256']) is None)):
        raise ValueError('Unsupported sealed candidate reference binding')
    return version


def _verify_result_binding(seal,data):
    version=_candidate_reference_version(seal)
    if len(data)!=seal['result_ref']['size_bytes']:
        raise ValueError('Sealed scientific bytes changed')
    if version is not None:
        import hashlib
        if hashlib.sha256(data).hexdigest()!=seal['result_sha256']:
            raise ValueError('Sealed result envelope changed')
    return version


def _sealed_choice_reuse(seal):
    """Saved choices need both the result and exact author bytes bound."""
    return (_candidate_reference_version(seal) is not None
        and 'raw_sha256' in seal)


def _raw_sha256(raw):
    import hashlib
    digest=hashlib.sha256()
    with raw.open('rb') as stream:
        for chunk in iter(lambda:stream.read(64*1024),b''):digest.update(chunk)
    return digest.hexdigest()


def _verify_raw_binding(seal, raw, *, raw_sha256=None):
    """Check the acquired author original before reusing any sealed choices."""
    if regular(raw).stat().st_size!=seal['raw_ref']['size_bytes']:
        raise ValueError('Sealed scientific bytes changed')
    if 'file_stat' in seal['raw_ref']:
        from . import experiments
        if experiments.proof(raw)['file_stat']!=seal['raw_ref']['file_stat']:
            raise ValueError('Sealed scientific original changed')
    _candidate_reference_version(seal)
    if 'raw_sha256' in seal and (raw_sha256 if raw_sha256 is not None else _raw_sha256(raw))!=seal['raw_sha256']:
        raise ValueError('Sealed scientific original digest changed')


def _candidate_resolution_facts(job, original, *, source, source_facts):
    """Produce immutable addressed inputs once for either sealed read path."""
    facts=dict(source_facts,job=job,owner=source)
    if 'prefix' not in job.get('history',{}):return facts
    from . import accepted_prefix, candidate_refs, generic_results
    identities=[]
    recommendation=original.get('candidate_recommendation')
    if isinstance(recommendation,str):identities.append(recommendation)
    nominations=original.get('candidate_nominations')
    if isinstance(nominations,dict):
        observed=facts.get('observation') or {}
        current=candidate_refs.references([dict(step=job['step'],role=job['role'],
            observation=dict(managed_calls=observed.get('managed_calls',[]),
                candidates=generic_results.candidates(observed.get('managed_calls',[]))))])
        for kind in ('representatives','extras'):
            for row in nominations.get(kind,[]) if isinstance(nominations.get(kind),list) else []:
                identity=row.get('candidate') if isinstance(row,dict) else None
                if isinstance(identity,str) and identity not in current.values():identities.append(identity)
    facts['candidate_rows']=accepted_prefix.original_candidates(source,job,identities)
    facts['candidate_short_aliases']=(accepted_prefix.original_short_alias_coverage(source,job)
        if any(candidate_refs.short_handle(identity) is not None for identity in identities) else True)
    return facts


def _current_candidate_payload(root, job, authored, *, inventory):
    """Resume one exact older publication with its staged interpretation."""
    from . import accepted_prefix, candidate_refs, originals
    publication=Path(root)/accepted_prefix.PENDING
    has_choices=(authored.get('candidate_recommendation') is not None
        or job['role']=='W' and authored.get('candidate_nominations') is not None)
    if has_choices and (publication.exists() or publication.is_symlink()):
        pending=read(regular(publication))
        seal=pending.get('prepared_seal')
        if isinstance(seal,dict) and 'raw_sha256' not in seal:
            if (pending.get('version')!=accepted_prefix.VERSION or pending.get('step')!=job['step']
                    or pending.get('job_ref')!=inventory.task_ref or seal.get('job_ref')!=inventory.task_ref
                    or pending.get('result_ref')!=seal.get('result_ref')):
                raise ValueError('Prepared scientific publication changed its exact terminal owner')
            raw=(Path(inventory.record)/'science-output.json').absolute()
            if seal.get('raw_ref',{}).get('path')!=str(raw):
                raise ValueError('Prepared scientific publication changed its author original')
            _verify_raw_binding(seal,raw)
            result=(host_record(workspace(root,job['step']))/'result.json').absolute()
            if seal.get('result_ref',{}).get('path')!=str(result):
                raise ValueError('Prepared scientific publication changed its result original')
            data=regular(result).read_bytes()
            _verify_result_binding(seal,data)
            owner=originals.node_from_head(root,job['step'],head=inventory.head)
            facts=_candidate_resolution_facts(job,authored,source=owner,source_facts=dict(
                job=job,owner=owner,observation=dict(managed_calls=inventory.managed_calls)))
            search_delta=pending.get('search_delta')
            snapshot=(search_delta.get('summary')
                if job['role']=='W' and authored.get('candidate_nominations') is not None
                and _candidate_reference_version(seal) is None and isinstance(search_delta,dict) else None)
            return _sealed_control(job,authored,seal,json.loads(data),root=root,
                source=owner,source_facts=facts,snapshot=snapshot)
        # Prepared publications retain their accepted interpretation, including
        # newer seals. Admission rules apply only before the first publication.
        return candidate_refs.control_payload(job,authored,root=root,inventory=inventory)
    return _admitted_candidate_payload(root,job,authored,inventory=inventory)


def _require_delivery_candidate(job, payload, *, rows, invalid):
    """Validate produced candidate facts without reopening accepted originals."""
    from . import candidate_refs
    identity=payload.get('candidate_recommendation')
    try:stopped=candidate_refs.stopped_reference(job,identity)
    except ValueError as error:
        if str(error)!='Stopped candidate reference is ambiguous':raise
        stopped=None;invalid=True
    if not invalid and isinstance(identity,str) and (identity in rows or stopped is not None):
        return
    from .output_repair import OutputRepairRequired
    raise OutputRepairRequired('candidate_recommendation_invalid',
        'Set candidate_recommendation to only one exact existing candidate ID or full listed reference. '
        'Unknown or ambiguous references cannot authorize delivery. Put rationale in route_reason and '
        'evidence, paths or SHA256 in scientific_result; do not append prose to the reference. '
        'Keep the same task and retained originals; no new work, rerun or resubmit.')


def _admitted_candidate_payload(root, job, authored, *, inventory=None):
    """Resolve current choices once; validate only an authority-bearing A delivery."""
    import errno
    from . import accepted_prefix, candidate_refs
    options=response_options(job)
    authority=(job['role']=='A' and not job.get('formal_review') and not options['advisory_assessment']
        and authored.get('next_action')=='deliver'
        and (options['final_only'] and options['final_delivery'] or options['delivery_review'] is not None))
    if not authority:
        return candidate_refs.control_payload(job,authored,root=root,inventory=inventory)
    evidence={};invalid=False;payload=authored
    try:
        payload=candidate_refs.control_payload(job,authored,root=root,inventory=inventory,
            resolution_evidence=evidence)
        identity=payload.get('candidate_recommendation')
        rows=evidence.setdefault('candidate_rows',{})
        # Frozen public mappings and implementation aliases can resolve without
        # a retained row read. Prove that exact resolved object at one point.
        if (isinstance(identity,str) and identity!=authored.get('candidate_recommendation') and identity not in rows
                and candidate_refs.stopped_reference(job,identity) is None):
            row=accepted_prefix.candidate(root,accepted_prefix.for_job(job),identity,allow_short=False)
            rows[row['observation']['id']]=row
    except FileNotFoundError:
        invalid=True
    except UnicodeEncodeError:
        invalid=True
    except ValueError as error:
        if (not isinstance(error,candidate_refs.UnresolvedCandidateReference)
                and str(error) not in {'Candidate reference is outside this frozen scientific task',
                    'Stopped candidate reference is ambiguous'}):raise
        invalid=True
    except OSError as error:
        if error.errno!=errno.ENAMETOOLONG:raise
        invalid=True
    rows=evidence.get('candidate_rows',{})
    _require_delivery_candidate(job,payload,rows=rows,invalid=invalid)
    return payload


def _sealed_control(job, original, seal, saved, *, root=None, source=None, source_facts=None, snapshot=None):
    """Select one historically frozen interpretation from exact whole projections.

    Unmarked releases used two resolver generations. Their saved byte count
    limits the finite original-derived outputs. A separately bound applicable
    nomination snapshot narrows equal-size variants. Older formats without a
    discriminator retain either exact whole historical projection; they cannot
    identify a coherent swap between equal-size resolver generations. New
    publications bind one explicit resolver generation and exact result bytes.
    """
    from . import candidate_refs
    def projection_key(value):
        # Python equates True with 1 and 1 with 1.0. Preserve JSON types
        # without imposing an order on author object keys in older envelopes.
        return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':'))

    version=_candidate_reference_version(seal)
    if version is not None:
        try:_verify_result_binding(seal,_projection_bytes(saved))
        except ValueError as error:
            raise ValueError('Result envelope differs from author science') from error
    if _sealed_choice_reuse(seal):
        # The digest binds the accepted IDs. Keep every other author slot exact,
        # including reasons and malformed advice inside nomination declarations.
        payload=copy.deepcopy(original)
        if isinstance(original.get('candidate_recommendation'),str):
            candidate=saved.get('candidate_recommendation')
            if isinstance(candidate,str):payload['candidate_recommendation']=candidate
        authored=payload.get('candidate_nominations')
        retained=saved.get('candidate_nominations')
        if job['role']=='W' and isinstance(authored,dict) and isinstance(retained,dict):
            for kind in ('representatives','extras'):
                rows=authored.get(kind);accepted=retained.get(kind)
                if not isinstance(rows,list) or not isinstance(accepted,list):continue
                for row,saved_row in zip(rows,accepted):
                    if not isinstance(row,dict) or not isinstance(saved_row,dict):continue
                    candidate=row.get('candidate')
                    if (isinstance(candidate,str) or isinstance(candidate,dict)
                            and all(isinstance(candidate.get(key),str) for key in ('call_id','artifact'))):
                        if 'candidate' in saved_row and (saved_row['candidate'] is None
                                or isinstance(saved_row['candidate'],str)):
                            row['candidate']=saved_row['candidate']
        if projection_key(result_projection(job,payload))!=projection_key(saved):
            raise ValueError('Result envelope differs from author science')
        return payload
    variants={}
    has_choices=any(original.get(key) is not None for key in ('candidate_nominations','candidate_recommendation'))
    generations=(version,) if version is not None else ((1,2) if has_choices else (2,))
    coverages=(True,False) if source_facts is not None and source_facts.get('candidate_short_aliases',True) is None else (None,)
    for generation in generations:
        for coverage in coverages:
            facts=(dict(source_facts,legacy_nomination_aliases=True)
                if source_facts is not None else None)
            if coverage is not None:facts['candidate_short_aliases']=coverage
            payload=candidate_refs.control_payload(job,original,root=root,source=source,
                source_facts=facts,version=generation)
            projected=result_projection(job,payload)
            if len(_projection_bytes(projected))==seal['result_ref']['size_bytes']:
                variants.setdefault(projection_key(projected),payload)
    nominations=(snapshot or {}).get('table',{}).get('nominations',{})
    if (len(variants)>1 and job['role']=='W'
            and nominations.get('source_step')==job['step']):
        variants={key:payload for key,payload in variants.items() if _snapshot_nominations(job,payload,snapshot)}
    key=projection_key(saved)
    if key not in variants:
        raise ValueError('Result envelope differs from author science')
    return variants[key]


def _snapshot_nominations(job,payload,snapshot):
    """Use the accepted publication's latest W preview as legacy evidence."""
    from . import candidate_nominations
    if job['role']!='W':return False
    stored=snapshot.get('table',{}).get('nominations')
    if not isinstance(stored,dict) or stored.get('source_step')!=job['step']:return False
    declarations=[row.get('declaration') for row in stored.get('by_mechanism_ref',{}).values()]
    available={row['candidate'] for row in [*declarations,*stored.get('latest_extras',[])]
        if isinstance(row,dict) and isinstance(row.get('candidate'),str)}
    preview=candidate_nominations._preview(scientific_field(job,payload,'candidate_nominations'),available=available)
    if preview is None:return False
    if (stored.get('latest_extras')!=preview['extras']
            or stored.get('diagnostics',[])!=preview['diagnostics']):return False
    declared=stored.get('by_mechanism_ref',{})
    # The reducer retains the last declaration for a repeated mechanism.
    latest={row['mechanism_ref']:(kind,row) for kind in ('representatives','gaps')
        for row in preview[kind]}
    authored={ref:(row.get('kind'),row.get('declaration')) for ref,row in declared.items()
        if row.get('source_step')==job['step']}
    return latest==authored


def _sealed_science(job, seal, raw, result, *, intent, root=None, source=None, source_facts=None):
    """Shared immutable science checks; no current control or authority reads."""
    if regular(result).stat().st_size != seal['result_ref']['size_bytes']:
        raise ValueError('Sealed scientific bytes changed')
    result_data=result.read_bytes()
    version=_verify_result_binding(seal,result_data)
    from . import author_closeout, originals
    options=response_options(job,author_closeout=author_closeout.author_intent(intent))
    source_evidence={}
    original=science_payload(raw,job['role'],job['handoff_protocol'],'selection' in job,
        source_evidence=source_evidence,**options)
    _verify_raw_binding(seal,raw,raw_sha256=source_evidence['raw_sha256'])
    choices=any(original.get(key) is not None for key in ('candidate_nominations','candidate_recommendation'))
    if source is None and source_facts is not None:source=source_facts.get('owner')
    if source is not None:root=originals.context_root(source)
    if choices and 'prefix' in job.get('history',{}) and source is None:
        raise ValueError('Immutable candidate resolution requires its exact source owner')
    snapshot=None
    if choices and source is not None and not _sealed_choice_reuse(seal):
        receipt=seal.get('observations') if job['role']=='W' else None
        source_facts=dict(source_facts or {},job=job,owner=source,seal=seal)
        if 'observation' not in source_facts:
            source_facts['observation']=(read(originals.resolve_ref(source,receipt))
                if receipt is not None else None)
        source_facts=_candidate_resolution_facts(job,original,source=source,source_facts=source_facts)
    if (job['role']=='W' and original.get('candidate_nominations') is not None
            and version is None and seal.get('breadth_snapshot') is not None):
        reference=seal['breadth_snapshot']
        snapshot=read(originals.resolve_ref(source,reference) if source is not None
            else originals.resolve_root_ref(root,reference))
    saved=json.loads(result_data)
    payload=_sealed_control(job,original,seal,saved,root=root,source=source,
        source_facts=source_facts,snapshot=snapshot)
    return payload,saved


def validate_original(source, *, _active=None, _memo=None, controls_only=False):
    """Validate retained source facts without renewing its execution grants."""
    from . import originals, qualification, formal_review, execution_inputs, history
    if _memo is None:
        return validate_original(source,_active=set(),_memo={},controls_only=controls_only)
    active = set() if _active is None else _active
    memo = {} if _memo is None else _memo
    key = (originals.identity_key(source.origin_identity), source.step)
    if key in active:
        raise ValueError('Scientific original dependency cycle')
    if key in memo:
        return memo[key]
    active = {*active, key}
    from . import handoff_state
    material_sources = {}
    job = originals.source_job(source)
    policy = originals.source_settings(source)
    from .protocol import require_job_format, require_settings_format
    require_job_format(job)
    require_settings_format(policy)
    job = handoff_state.material_inputs(originals.context_root(source), job,
        sources=material_sources, source=source)
    job_path = originals.resolve_ref(source, dict(path=f'jobs/{source.step:03d}.json'))
    seal = read(originals.source_record(source, 'result-identity.json'))
    _candidate_reference_version(seal)
    if seal['job_ref'] != dict(path=str(Path(source.original_root)/'jobs'/f'{source.step:03d}.json')):
        raise ValueError('Source seal changed its exact original job')
    if controls_only and not source.inherited and source.native_record is None:
        native=Path(seal['raw_ref']['path']).parent
        origin=Path(source.original_root)/'native-evidence'/f'{source.step:03d}'
        relative=native.relative_to(origin)
        if relative.parts and (len(relative.parts)!=2 or relative.parts[0]!='continuations'
                or not relative.parts[1].isdecimal() or relative.parts[1]!=f'{int(relative.parts[1]):03d}'):
            raise ValueError('Source seal lost its exact native attempt')
        source=originals.NodeSource(source.origin_identity,source.step,source.original_root,source.storage_root,
            native_record=native.relative_to(source.original_root).as_posix())
    intent = read(originals.source_record(source, 'native-intent.json'))
    outcome_record = originals.source_record(source, 'native-outcome.json').parent
    saved_outcome = read(regular(outcome_record / 'native-outcome.json'))
    outcome = native_outcome(outcome_record,
        original_record=Path(seal['raw_ref']['path']).parent,
        output_path=(originals.resolve_ref(source, seal['raw_ref'])
            if saved_outcome.get('stop_reason') == 'native_failure_event' else None))
    raw = None if controls_only else originals.resolve_ref(source,seal['raw_ref'])
    result = originals.resolve_ref(source,seal['result_ref'])
    raw_ref=_native_output_identity(Path(source.original_root),source.step,intent,outcome,source=source)
    if (intent.get('task_ref') != seal['job_ref'] or outcome.get('returncode') != 0
            or outcome.get('stop_reason')
            or not isinstance(raw_ref,dict)
            or raw_ref != {key:seal['raw_ref'][key] for key in ('path','size_bytes')}):
        raise ValueError('Source terminal lost its exact original task/output')
    if controls_only:
        result_data=result.read_bytes()
        _verify_result_binding(seal,result_data)
        saved=json.loads(result_data)
        payload=saved
    else:
        payload,saved=_sealed_science(job,seal,raw,result,intent=intent,source=source)
    if ('relayed_material_refs' in seal and seal['relayed_material_refs'] !=
            _relayed_materials(job, payload, seal.get('selected_inputs', []))):
        raise ValueError('Relayed material receipts changed')
    if not controls_only:
        for ref in [*job.get('global_materials', []), *job.get('direct_refs', []),
                    *job.get('direct_materials', []), *job.get('history', {}).get('files', []),
                    *job.get('history', {}).get('execution_recovery_materials', [])]:
            originals.resolve_ref(source, dict(path=f'project/nodes/{source.step:03d}/' + ref['path'],
                **{field: ref[field] for field in ('size_bytes',) if field in ref}))
        for row in job.get('history', {}).get('nodes', []):
            parent = originals.dependency(source, row['step'], seal_ref=row['seal_ref'])
            validate_original(parent,_active=active,_memo=memo,controls_only=controls_only)
    for row in job.get('direct_originals', job.get('direct_refs', [])):
        step = int(Path(row['path']).parts[2])
        parent = originals.dependency(source, step)
        parent_seal = read(originals.source_record(parent, 'result-identity.json'))
        if row['size_bytes'] != parent_seal['raw_ref']['size_bytes']:
            raise ValueError('Source direct original changed its exact producer')
    qualification.validate_original(source,job,seal,controls_only=controls_only)
    history.validate_observation_original(source,job,seal,controls_only=controls_only)
    if ((seal.get('control_outcome') or {}).get('worker_delivery') or {}).get('facts_ref') is not None:
        from . import worker_delivery
        worker_delivery.validate_original(Path(source.storage_root),source,job,seal,controls_only=controls_only)
    execution_inputs.validate_original(source,job,seal,controls_only=controls_only)
    formal_review.validate_original(source,job,seal,payload,controls_only=controls_only)
    if not controls_only:
        for material in seal.get('materials', []):
            logical = Path(material['source'])
            if not logical.is_absolute() or not logical.is_relative_to(Path(source.original_root)):
                raise ValueError('Source material escaped its original producer')
            originals.resolve_ref(source, dict(material, path=logical.relative_to(source.original_root).as_posix()))
    memo[key] = saved
    return saved


def validate(work: Path):
    root = work.parents[2]
    from . import originals, execution
    if originals.inherited(root, int(work.name)):
        return validate_original(originals.node(root, int(work.name)))
    job_path = root / 'jobs' / f'{int(work.name):03d}.json'
    material_sources = {}
    job = read_job(job_path, sources=material_sources)
    from .protocol import require_current
    require_current(root, job)
    record = host_record(work)
    seal = read(regular(record / 'result-identity.json'))
    from . import history
    observed=(read(root/seal['observations']['path']) if seal.get('observations') else {})
    calls=observed.get('managed_calls',[])
    history._validate_managed(root,job,calls)
    inventory=CurrentInventory(root,job,execution.record(root,job['step']),
        len(execution.records(root,job['step']))-1,calls,{},policy=settings(root,job),
        task_ref=record_ref(job_path),configuration_revision=job.get('configuration_revision'),
        material_sources=material_sources)
    if (seal.get('control_outcome') or {}).get('worker_delivery',{}).get('facts_ref'):
        from . import worker_delivery
        inventory.delivery=worker_delivery._validate(root,job,inventory.record,inventory=inventory)

    from . import execution
    native_record = execution.record(root, job['step'])
    intent = read(regular(native_record / 'native-intent.json'))
    outcome = native_outcome(native_record)
    raw = regular(native_record / 'science-output.json')
    result = regular(record / 'result.json')
    conclusion = work / 'conclusion.json'
    native_raw_ref=_native_output_identity(root,job['step'],intent,outcome,job=job)
    if seal.get('final_a_completion') != _final_a_seal(native_record, outcome):
        raise ValueError('Final A completion receipt identity changed')
    if (seal['job_ref'] != record_ref(job_path) or intent['task_ref'] != record_ref(job_path)
            or {key:seal['raw_ref'][key] for key in ('path','size_bytes')} != file_ref(raw) or seal['result_ref'] != file_ref(result)
            or native_raw_ref != {key:seal['raw_ref'][key] for key in ('path','size_bytes')}):
        raise ValueError('Scientific node identity changed')
    if (conclusion.exists() or conclusion.is_symlink()) and regular(conclusion).stat().st_size!=seal['raw_ref']['size_bytes']:
        raise ValueError('Saved scientific conclusion projection changed')
    from . import candidate_refs
    owner=originals.NodeSource(dict(goal_id=inventory.policy['goal_id'],
        settings_ref=dict(path=str(root.absolute()/'settings.json'))),job['step'],str(root.absolute()),root.absolute())
    payload,saved = _sealed_science(job, seal, raw, result, intent=intent, root=root,
        source=owner,source_facts=dict(job=job, observation=observed))
    # The sealed interpretation belongs to this exact accepted attempt. New
    # optional-field readers cannot reinterpret already sealed scientific work.
    if not isinstance(seal.get('control_outcome'),dict):
        raise ValueError('Current scientific attempt has no control outcome')
    delivery_facts=(seal['control_outcome'].get('worker_delivery') or {}).get('facts_ref')
    if delivery_facts is not None:
        from . import worker_delivery
        if delivery_facts!=record_ref(regular(native_record/worker_delivery.FACT_NAME)):
            raise ValueError('Final W scientific evidence differs from its seal')
        worker_delivery.validate(root,job,native_record,inventory=inventory,source_attempt=intent.get('attempt',0))
    from . import correction
    correction.validate_payload(root, job, payload)
    unresolved = dict(items=[], omitted_count=0)
    if seal.get('entry_points', []) != artifact_entry_points(work, payload, seal['materials'], job['handoff_protocol'], unresolved):
        raise ValueError('Scientific deliverable entry points changed')
    if seal.get('unresolved_links') != unresolved:
        raise ValueError('Scientific unresolved link receipt changed')
    from . import material_references
    if seal.get('selected_inputs', []) != material_references.selected_record(
            _accept_selected_inputs(work, payload, job,_policy=inventory.policy,_sources=material_sources)):
        raise ValueError('Selected implementation receipts changed')
    if ('relayed_material_refs' in seal and seal['relayed_material_refs'] !=
            _relayed_materials(job, payload, seal.get('selected_inputs', []))):
        raise ValueError('Relayed material receipts changed')
    _validate_inputs(root, work, job,_policy=inventory.policy,_sources=material_sources)
    from . import execution_inputs
    execution_inputs.validate_seal(root, job, seal)
    if 'pending_executions' in seal:
        from .execution_resume import verify_pending_set
        verify_pending_set(root, seal)
    from . import qualification
    qualification.validate_outputs(root, job, seal)
    from . import formal_review
    formal_review.validate_seal(root,job,payload,seal)
    from . import history
    history.validate_observation(root, job, seal,inventory=inventory)
    for ref in seal['materials']:
        path = regular(originals.material_path(root, ref))
        if path.stat().st_size != ref['size_bytes']:
            raise ValueError('Scientific original changed')
    return saved


def _validate_task_view(root, work, job, *, view, review_binding=None):
    """Check frozen scientific input bindings, not a later prompt generator."""
    if job.get('formal_review'):
        from . import formal_review, user_guidance
        expected_guidance=user_guidance.public(job)
        review=view.get('review') if isinstance(view,dict) else None
        if (not isinstance(view,dict) or view.get('role')!=job['role']
                or view.get('question')!=job['instruction']
                or view.get('global_inputs')!=[row['path'] for row in job['global_materials']]
                or view.get('final_response')!=list(formal_review.schema()['properties'])
                or view.get('outputs')!='artifacts/'
                or 'public_root' in view
                or not isinstance(review,dict) or 'instruction' in review
                or ('role_purpose_instruction' in job and view.get('role_contract')!=job['role_purpose_instruction'])
                or ('user_guidance' in view)!=('user_guidance' in expected_guidance)
                or view.get('user_guidance')!=expected_guidance.get('user_guidance')):
            raise ValueError('Frozen formal review task changed')
        direct_paths=[row['path'] for row in job['direct_materials']]
        selected=job.get('selected_inputs',[])
        expected_subject=(selected[0]['material']['path'] if len(selected)==1
            else direct_paths[0] if direct_paths else None)
        if expected_subject is None or review.get('subject')!=expected_subject or expected_subject not in direct_paths:
            raise ValueError('Frozen formal review task changed')
        compiled=None
        expected_impl=None
        if 'inputs/review/scientific-implementation.json' in direct_paths:
            expected_impl='inputs/review/scientific-implementation.json'
        else:
            compiled=review_binding['compiler']
            if compiled is not None and 'code_version' in compiled[1]:
                expected_impl='inputs/review/scientific-implementation.json'
        if expected_impl is not None:
            expected_inputs=[path for path in direct_paths if path!=expected_subject and path!=expected_impl]
            if (review.get('scientific_implementation')!=expected_impl
                    or review.get('scientific_inputs')!=expected_inputs):
                raise ValueError('Frozen formal review task changed')
        elif ('scientific_implementation' in review or 'scientific_inputs' in review
                or compiled is None and direct_paths!=[expected_subject]):
            raise ValueError('Frozen formal review task changed')
        return view
    from . import shared_input_views
    shared_input_views.validate_task_from_facts(job,view)
    return view


def _validate_assessment_handoff(root, job, *, base, head, sources, members):
    """Validate frozen assessment handoff bindings without regenerating summaries."""
    handoff = job['assessment_handoff']
    if not isinstance(handoff, dict) or set(handoff) - {'current_w', 'current_h', 'previous_a', 'reassessment'}:
        raise ValueError('Assessment sources changed their exact W/H decision lineage')
    direct_refs = {ref['path'] for ref in job['direct_refs']}
    for key in ('current_w', 'current_h'):
        if key in handoff and (not isinstance(handoff[key], str) or handoff[key] not in direct_refs):
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
    from . import accepted_prefix
    prefix = accepted_prefix.for_job(job)
    for key, role in (('current_w', 'W'), ('current_h', 'H')):
        if key in handoff:
            step = int(Path(handoff[key]).parts[2])
            if step not in members:
                members[step] = accepted_prefix.member(root, prefix, step)
            _load_parent_source(root,step,base=base,head=head,sources=sources,members=members,prefix=prefix)
            if sources[step]['job']['role'] != role:
                raise ValueError('Assessment sources changed their exact W/H decision lineage')
    if 'previous_a' in handoff:
        prior = handoff['previous_a']
        if not isinstance(prior, dict) or type(prior.get('step')) is not int or not 0 < prior['step'] < job['step']:
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        step = prior['step']
        if step not in members:
            members[step] = accepted_prefix.member(root, prefix, step)
        _load_parent_source(root, step, base=base, head=head, sources=sources, members=members, prefix=prefix)
        if sources[step]['job']['role'] != 'A':
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        if prior.get('original') != f'inputs/context/{step:03d}/scientific-original.json':
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        original = _assessment_original(handoff, sources=sources)
        if original is not None and [row for row in job['history']['inputs'] if row['path'] == original['path']] != [original]:
            raise ValueError('Assessment original differs from its exact producer')
        materials = prior.get('materials')
        if not isinstance(materials, list) or any(not isinstance(item, str) for item in materials):
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        if not set(materials) <= {row['path'] for row in job['direct_materials']}:
            raise ValueError('Assessment materials are absent from its exact inputs')
    if 'reassessment' in handoff:
        reassess = handoff['reassessment']
        if not isinstance(reassess, dict) or not isinstance(reassess.get('previous_a'), dict):
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        prev = reassess['previous_a']
        step = prev.get('step')
        if type(step) is not int or not 0 < step < job['step']:
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        if step not in members:
            members[step] = accepted_prefix.member(root, prefix, step)
        _load_parent_source(root, step, base=base, head=head, sources=sources, members=members, prefix=prefix)
        if sources[step]['job']['role'] != 'A':
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        expected_original = 'inputs/history/' + str(Path(members[step]['navigation']['path']).parent) + '/science.json'
        if prev.get('original') != expected_original:
            raise ValueError('Assessment sources changed their exact W/H decision lineage')
        if 'prior_assessments' in reassess:
            rows = reassess['prior_assessments']
            if not isinstance(rows, list):
                raise ValueError('Assessment sources changed their exact W/H decision lineage')
            for row in rows:
                if not isinstance(row, dict) or type(row.get('step')) is not int or not 0 < row['step'] < job['step']:
                    raise ValueError('Assessment sources changed their exact W/H decision lineage')
                prior_step = row['step']
                if prior_step not in members:
                    members[prior_step] = accepted_prefix.member(root, prefix, prior_step)
                member = members[prior_step]
                expected_prior = 'inputs/history/' + str(Path(member['navigation']['path']).parent) + '/science.json'
                if row.get('original') != expected_prior:
                    raise ValueError('Assessment sources changed their exact W/H decision lineage')


def _validate_inputs(root, work, job, *, _policy=None, _sources=None, preparing_author=False):
    from . import accepted_budget
    base=settings(root)
    head=accepted_budget.load(root,base=base)
    if read_accepted_job(root,job['step'],head=head)!=job_record(job):
        raise ValueError('Scientific inputs differ from their accepted canonical job')
    policy=settings_for_job(root,job,base=base,head=head) if _policy is None else _policy
    return load_validated_input_facts(root,work,job,base=base,policy=policy,head=head,
        sources=_sources, preparing_author=preparing_author)['document']


def validate_worker_delivery_owner(job, policy):
    owner_enabled=(policy.get('delivery_review_policy') or {}).get('worker_delivery_owner') is True
    if (('worker_delivery_owner' in job) != owner_enabled
            or owner_enabled and job['worker_delivery_owner'] is not True):
        raise ValueError('Worker delivery owner differs from its frozen configuration policy')


def validate_worker_review_consultation(job, policy):
    review_disabled=(policy.get('delivery_review_policy') or {}).get('worker_review_consultation') is False
    if (('worker_review_consultation' in job) != review_disabled
            or review_disabled and job['worker_review_consultation'] is not False):
        raise ValueError('Worker review consultation differs from its frozen configuration policy')


def load_validated_input_facts(root,work,job,*,base,policy,head,sources=None,preparing_author=False,review_binding=None):
    from .protocol import require_job_format, require_settings_format
    require_job_format(job)
    require_settings_format(base)
    require_settings_format(policy)
    task_view=read_accepted_task(root,job['step'],head=head,
        members=('science_task',))['science_task']
    sources = {} if sources is None else sources
    if job.get('formal_review') and review_binding is None:
        from . import formal_review
        review_binding = formal_review.input_binding(root, job['formal_review'], sources=sources)
    if job.get('fork_source') is not None:
        from . import fork_runtime, fork_sources, formal_review, engineering
        selected=fork_sources.selected_task(root, material_sources=sources)
        facts=fork_runtime._load_selected_job_facts(root,work,job,base=base,policy=policy,head=head,
            selected=selected, preparing_author=preparing_author)
        document=facts['inputs']['document']
        formal_review.validate_bound_job(root,job,binding=review_binding,settings=policy,base=base)
        engineering.validate_job(root, job, selected=selected)
        return dict(document=document, sources=facts['sources'], inputs=facts['inputs'],task_view=task_view,
            review_binding=review_binding,
            inherited_supervision_admission=facts.get('inherited_supervision_admission',False))
    from . import budget,accepted_budget,accepted_prefix
    events=budget._events_from_state(head)[0]
    report = budget._validate_final_report_inputs_from_facts(root,job,policy=policy,
        events=events)
    accepted=(head.current_job if head.current_job is not None and head.current_job['step']==job['step']
        else head.row(f'job/{job["step"]:03d}'))
    if accepted is None or accepted['prefix']!=accepted_prefix.for_job(job):
        raise ValueError('Scientific input prefix differs from its accepted job')
    if accepted['input_search_ref']!=job['history']['breadth_snapshot']:
        raise ValueError('Scientific breadth input differs from its accepted snapshot')
    if report is not None and 'search' in job:
        raise ValueError('Final report input history changed its exact sealed prefix')
    resumed = budget._normal_resume_from_facts(root,job['step'],events=events)
    expected_resume = (budget._event_ref(root,resumed) if resumed is not None and job.get('purpose') in (None,'formal_review') and not job.get('final_report') else None)
    if job.get('normal_resume') != expected_resume:
        raise ValueError('Scientific task changed its exact normal resume boundary')
    from . import formal_review
    formal_review.validate_bound_job(root,job,binding=review_binding,settings=policy,base=base)
    from . import qualification
    members={}
    for ref in job['direct_refs']:
        step=int(Path(ref['path']).parts[2])
        _load_parent_source(root,step,base=base,head=head,sources=sources,members=members,
            prefix=accepted_prefix.for_job(job))
    delivery_review.validate_parent(job,sources)
    delivery_review.validate_state_parent(job,sources=sources,selected=policy.get('delivery_review_policy'))
    validate_worker_delivery_owner(job,policy)
    validate_worker_review_consultation(job,policy)
    inputs=qualification.input_facts(root,job,base=base,head=head,sources=sources,
        review_binding=review_binding)
    document=qualification.validate_inputs_from_facts(root,job,facts=inputs)
    from . import execution_authority
    authority_facts=execution_authority.job_facts(root,job,base=base,policy=policy,sources=sources)
    execution_authority.validate_job(root,job,facts=authority_facts)
    if 'source_provenance' in job and job.get('source_restrictions') != qualification.status_from_facts(job,document,facts=inputs):
        raise ValueError('Frozen source restriction view changed')
    if job.get('experiment_mode')!=policy.get('experiment_mode'):
        raise ValueError('Frozen experiment mode differs from its original settings')
    selected=policy.get('execution_config')
    if job.get('execution_config_record')!=selected:
        raise ValueError('Frozen execution selection differs from its original settings')
    if job['role']=='W' and job.get('worker_fragment_policy')!=policy.get('worker_fragment_policy'):
        raise ValueError('Frozen W continuation configuration differs from its original settings')
    if job.get('candidate_nomination_policy') is not None and job['candidate_nomination_policy']!=policy.get('candidate_nomination_policy'):
        raise ValueError('Frozen candidate nomination configuration changed')
    if job.get('audit_projection_version') == 1:
        if (job['history'].get('audit_projection_version') != 1
                or job['history'].get('adjacent_audit') != job.get('candidate_audit')):
            raise ValueError('Frozen audit projection differs from its task boundary')
    if job.get('role_guidance') and job.get('native_role_instruction') != job['role_guidance']:
        raise ValueError('Native role instruction differs from its frozen scientific guidance')
    task_view=_validate_task_view(root,work,job,view=task_view,review_binding=review_binding)
    if job['global_materials'] != _global_materials(root,base=base):
        raise ValueError('Bound global context changed')
    if job.get('purpose')=='worker_consultation':
        target=job.get('evidence_return') or {}
        requested=sources.get(target.get('step'))
        _validate_worker_consultation(job,requested)
    if job['role']=='W':
        from . import continuation
        if job.get('worker_continuation')!=continuation.consultation_binding(root,job,parents=sources):
            raise ValueError('Worker continuation changed its exact consultation originals')
        if ('delivery_context' in job and (job.get('worker_continuation') is None
                or job['delivery_context'] is None
                or job['delivery_context']!=continuation.delivery_context_from_facts(job,parents=sources))):
            raise ValueError('Delivery correction context changed its exact retained subject')
    if job.get('purpose') == 'closeout':
        from . import budget, delivery
        boundary = job.get('closeout_begin') or {}
        events, _ = budget._events_from_state(head)
        begin = next((event for event in events if event['kind'] == 'closeout_begin' and event['seq'] == boundary.get('seq')), None)
        if (job['purpose'] != 'closeout' or job['role'] not in {'A','W'} or job['role']=='W' and job.get('engineering_repair') is None or begin is None
                or job.get('source_cutoff') != begin['source_cutoff'] or job['step'] < begin['first_step']
                or job.get('closeout_begin') != dict(seq=begin['seq'],record=record_ref(root/'control-ledger'/f'{begin["seq"]:06d}.json'))):
            raise ValueError('Closeout task boundary changed')
        if job.get('stopped_candidates') is not None:
            from . import stopped_candidates
            stopped_candidates.validate(root,job['stopped_candidates'],job=job)
            expected=stopped_candidates.inputs(job['stopped_candidates'])
            actual=[row for row in job['history']['inputs'] if row.get('kind')=='stopped_experiment_original']
            if actual!=expected:raise ValueError('Stopped experiment inputs changed their frozen originals')
            stopped_candidates.verify_originals(root,job['stopped_candidates'],job=job)
            stopped=begin.get('stopped_original')
            if (not job.get('final_only') or begin['mode']!='final' or job['step']!=begin['first_step']
                    or stopped is None or job['stopped_candidates']['source_step']!=stopped['step']
                    or dict(path=job['stopped_candidates']['job_ref']['path'])!=stopped['job_ref']):
                raise ValueError('Stopped candidate input boundary changed')
        from . import engineering
        if not job.get('final_only'):
            expected_sources = begin['delivery_sources']
            repaired = [number for number in engineering.steps(root,job['step']) if number > begin['source_cutoff']]
            if repaired:
                nodes = [*expected_sources['source_nodes'], *[dict(step=number,
                    seal_ref=record_ref(host_record(workspace(root,number))/'result-identity.json')) for number in repaired]]
                expected_sources = delivery.catalogue_sources(root,nodes)
            if job.get('delivery_sources') != expected_sources:
                raise ValueError('Closeout candidate originals differ from their immutable preparation')
        for ref in job['direct_refs']:
            accepted_prefix.member(root,accepted_prefix.for_job(job),int(Path(ref['path']).parts[2]))
        delivery.validate_sources(root, job['delivery_sources'], job=job)
        delivery_catalogue(work, job, publish=False)
        from . import shortlist
        if job.get('selection') != (shortlist.marker(root,job['step']) if job['role']=='A' and policy.get('selection_policy') is not None else None):
            raise ValueError('Closeout comparison differs from its frozen control screening')
    from . import engineering
    engineering.validate_job(root,job)
    from . import correction
    correction.validate_job(root, job)
    from . import semantic
    semantic.validate_job(root, job)
    from . import history
    recovery_inputs = history.validate(root, work, job['history'])
    if 'assessment_handoff' in job:
        _validate_assessment_handoff(root, job, base=base, head=head, sources=sources, members=members)
    expected = []
    previous = f'inputs/parents/{job["step"] - 1:03d}/conclusion.json'
    if job.get('formal_review'):
        expected=review_binding['selected']
    elif any(ref['path'] == previous for ref in job['direct_refs']):
        from . import handoff_state
        predecessor = sources[job['step']-1]
        expected = handoff_state.selected_materials(root,predecessor['seal'],sources=sources,
            base=base,source=predecessor['owner'])
    if job.get('selected_inputs', []) != expected:
        raise ValueError('Bound implementation selection differs from its predecessor')
    from . import originals
    previous_seal = sources[job['step']-1]['seal'] if any(
        ref['path'] == previous for ref in job['direct_refs']) else {}
    if job.get('input_selection_status') != previous_seal.get('control_outcome', {}).get('selection_status', 'applied'):
        raise ValueError('Bound implementation resolution differs from its predecessor')
    if job.get('control_diagnostics') != previous_seal.get('control_outcome', {}).get('diagnostics', []):
        raise ValueError('Bound control diagnostics differ from their predecessor')
    if any(row['material'] not in job['direct_materials'] for row in expected):
        raise ValueError('Selected implementation is absent from bound materials')
    registration = _active_inputs(root, work, preparing_author=preparing_author)
    for row, original in recovery_inputs:
        _check_display(registration, work, row, original)
    global_paths={}
    for row in job['global_materials']:
        global_paths[row['path']]=originals.resolve_root_ref(root, dict(row,path=row['source']))
        _check_display(registration, work, row, global_paths[row['path']])
    if [row['path'] for row in job.get('direct_originals',[])]!=[row['path'] for row in job['direct_refs']]:
        raise ValueError('Scientific parent view lost its exact original')
    for ref in job['direct_refs']:
        _accept_parent_public(root,job,ref,source=sources[int(Path(ref['path']).parts[2])],
                              registration=registration)
    for ref in job['direct_materials']:
        path = regular(inputs['material_paths'][ref['path']])
        if path.stat().st_size != ref['size_bytes']:
            raise ValueError('Scientific original changed')
        _check_display(registration, work, ref, path, sources=sources)
    return dict(document=document, sources=sources, inputs=inputs,task_view=task_view,global_paths=global_paths,
        review_binding=review_binding)


def _validate_inputs_from_facts(root,work,job,*,base,policy,head):
    return load_validated_input_facts(root,work,job,base=base,policy=policy,head=head)['document']


@owner_effect
def seal_result(root: Path, step: int, *, inventory=None):
    root=Path(root)
    work = workspace(root, step)
    record = host_record(work)
    if (record / 'result-identity.json').exists():
        from .protocol import require_current
        require_current(root,read(regular(root/'jobs'/f'{step:03d}.json')))
        from . import handoff_state,accepted_prefix
        accepted_prefix.reconcile(root)
        return handoff_state.read_sealed(root, step)
    if inventory is None:
        return seal_result_from_inventory(root,step,inventory=accept_current_inventory(root,step))
    _inventory_identity(root,step,inventory)
    if inventory.policy is None:
        raise ValueError('Current inventory requires its produced policy')
    head=_current_inventory_head(root,step,inventory)
    from .protocol import require_current_job
    require_current_job(root,base=head.base,job=inventory.job,retained=inventory.job,policy=inventory.policy)
    return _seal_result(root,step,inventory=inventory)


@owner_effect
def seal_result_from_inventory(root: Path, step: int, *, inventory):
    """Seal the inventory produced and terminally accepted by this operation."""
    root=Path(root)
    if inventory.base is None or inventory.policy is None:
        raise ValueError('Current inventory requires its produced base and policy')
    _validate_current_inventory_owner(root,step,inventory,head=inventory.head)
    from .protocol import require_current_job
    require_current_job(root,base=inventory.base,job=inventory.job,retained=inventory.job,policy=inventory.policy)
    return _seal_result(root,step,inventory=inventory)


def _seal_result(root,step,*,inventory):
    """Publish this operation's accepted science without rebuilding its facts."""
    _inventory_identity(root,step,inventory)
    from . import execution
    work=workspace(root,step);record=host_record(work)
    job_path=root/'jobs'/f'{step:03d}.json'
    job=inventory.job
    native_record = inventory.record
    intent=inventory.native_intent
    if intent['task_ref'] != inventory.task_ref:
        raise ValueError('Native launch task changed')
    outcome=inventory.native_outcome
    if inventory.policy is None:
        raise ValueError('Current inventory requires its produced policy')
    policy=inventory.policy
    from . import worker_delivery
    from . import budget
    final = budget._final_a_return_from_facts(root,job,intent,policy=policy,
        events=budget._events_from_state(inventory.head)[0])
    budget._validate_final_a_receipt_from_facts(intent,outcome,
        policy=policy,meter=inventory.native_meter,accepted=final,check_completion=False)
    native_raw_ref=outcome.get('raw_ref')
    if (type(outcome.get('returncode')) is not int or outcome['returncode'] != 0
            or outcome.get('stop_reason')
            or (final is not None or budget.final_a_usage_unknown(final, outcome['usage']))
                and not budget.native_completion_known(outcome, policy, job=job)):
        raise IncompleteNativeTurnError('Terminal scientific output is unverified or changed',
            inventory=inventory, record=native_record, outcome=outcome)
    from . import author_closeout
    if any(author_closeout.author_intent(item) for item in inventory.intents):
        if inventory.author_verified is None:
            raise ValueError('Author publication requires its accepted authorization facts')
        author_closeout._validate_verified_intent(root,job,intent,inventory.author_verified)
    raw_path = native_record / 'science-output.json'
    pending = native_record / 'result.pending.json'
    if outcome.get('output_status') == 'missing':
        if (outcome.get('raw_ref') is not None or raw_path.exists() or raw_path.is_symlink()
                or pending.exists() or pending.is_symlink()):
            raise ValueError('Missing final output identity changed')
        from .output_repair import OutputRepairRequired
        raise OutputRepairRequired('missing_output', 'Return complete scientific JSON; preserve original facts/plans/limits. No work this repair turn; reuse prior results/checkpoints only if they exist.')
    raw = regular(raw_path)
    if native_raw_ref != file_ref(raw):
        raise ValueError('Terminal scientific output is unverified or changed')
    if inventory.output_error is not None:
        raise inventory.output_error
    value = envelope(job,inventory.payload)
    if job['role']=='W':
        from . import managed_wait
        managed_wait.before_seal(root,job,native_record,inventory=inventory)
        if worker_delivery.applicable(job):
            from . import checkpoint
            if not (native_record/'checkpoint.json').exists():
                inventory.checkpoint
            else:checkpoint.validate(root,job,native_record,inventory=inventory)
        from . import candidate_nominations
        candidate_nominations.require(root,job,value,inventory=inventory)
    control = None
    from . import semantic
    from .output_repair import WorkRepairRequired, OutputRepairRequired
    try:
        control = semantic.outcome(root, job, value,inventory=inventory)
    except WorkRepairRequired as error:
        error.inventory=inventory
        raise
    except OutputRepairRequired as error:
        error.inventory=inventory
        inventory.output_error=error
        raise
    wait_error=(inventory.stage_end or {}).get('public_error')
    if wait_error is not None:
        control=dict(control,execution_wait_error=wait_error)
    from . import correction
    correction.validate_payload(root, job, value)
    materials = collect_materials(root, step,inventory=inventory)
    unresolved = dict(items=[], omitted_count=0)
    entry_points = artifact_entry_points(work, value, materials, job['handoff_protocol'], unresolved)
    selected = selected_inputs(inventory)
    relayed = _relayed_materials(job, inventory.payload, selected)
    from . import material_references
    observations = None
    from . import history
    history.validate_recommendation(job, value, root=root)
    from .execution_resume import capture_pending
    # Freeze the final attempt only after delivery/repair gates, and before
    # result snapshots or conclusions. A busy namespace leaves these untouched.
    pending_executions = capture_pending(root, job)
    observations = history.capture(root, job, value, materials,inventory=inventory)
    if raw.stat().st_mode & 0o777 != 0o400:raw.chmod(0o400)
    from . import experiments
    raw_ref=experiments.proof(raw)
    raw_sha256=_raw_sha256(raw)
    if inventory.raw_sha256 is not None and inventory.raw_sha256!=raw_sha256:
        raise ValueError('Accepted scientific original digest changed')
    inventory.raw_sha256=raw_sha256
    private_materials=[dict(row,file_stat=experiments.proof(
        Path(row['source']))['file_stat']) for row in materials]
    projected=scientific_projection(value,'node:%03d/scientific-output' % job['step'])
    from . import accepted_prefix
    publication=root/accepted_prefix.PENDING
    if publication.exists() or publication.is_symlink():
        if regular(record/'result.json').read_bytes()!=_projection_bytes(projected):
            raise ValueError('Prepared scientific result changed its accepted interpretation')
    else:write(record / 'result.json',projected)
    execution_ref=execution._reference(inventory.chain)
    import hashlib
    seal = dict(result_ref=file_ref(record / 'result.json'), raw_ref=raw_ref,
          candidate_reference_version=2,
          raw_sha256=raw_sha256,
          result_sha256=hashlib.sha256(_projection_bytes(projected)).hexdigest(),
          job_ref=inventory.task_ref, materials=private_materials, entry_points=entry_points,
          scope='Exact bytes and direct lineage; not scientific qualification',
          **(dict(execution_ref=execution_ref) if execution_ref is not None else {}),
          **(dict(control_outcome=control) if control is not None else {}),
          unresolved_links=unresolved,
          **(dict(selected_inputs=material_references.selected_record(selected)) if selected else {}),
          **(dict(relayed_material_refs=relayed) if relayed is not None else {}),
          **(dict(observations=observations) if observations else {}))
    observed_inputs=history.validate_current_observation(root,job,seal,inventory=inventory)
    inventory.observation=observations
    if observations is not None:
        observer_unknown=(policy.get('history_observer') is not None and
            (observed_inputs is None or not observed_inputs['complete']))
        inventory.additional_inputs=((bool(inventory.managed_calls) if inventory.input_coverage is None else
            not all(row['complete'] for row in inventory.input_coverage)) or observer_unknown)
    final_completion = _final_a_seal(native_record, outcome)
    if final_completion is not None:
        seal['final_a_completion'] = final_completion
    from . import execution_inputs
    compiled = execution_inputs.capture(root, job, private_materials)
    if compiled:
        seal['compiled_implementations'] = compiled
    if pending_executions is not None:
        seal['pending_executions'] = pending_executions
    if 'source_provenance' in job:
        from . import qualification
        seal['source_provenance'] = qualification.seal_outputs(root, job, seal,inventory=inventory)
    if job.get('formal_review_version')==1:
        from . import formal_review
        seal['native_authorship']=formal_review.capture_participants(root,job)
        if job.get('formal_review'):
            seal['formal_review']=formal_review.seal_bound_review(root,job,value,seal,binding=inventory.review_binding)
    # These are the remaining publication gates. Captures above already checked
    # the exact current inputs, execution, selection, material and compilation
    # originals; publication must not reopen that same complete acceptance.
    conclusion=work/'conclusion.json'
    if (conclusion.exists() or conclusion.is_symlink()) and regular(conclusion).stat().st_size!=raw_ref['size_bytes']:
        raise ValueError('Saved scientific conclusion projection changed')
    if not isinstance(control,dict):
        raise ValueError('Current scientific attempt has no control outcome')
    delivery_facts=(control.get('worker_delivery') or {}).get('facts_ref')
    if delivery_facts is not None:
        if delivery_facts!=record_ref(regular(native_record/worker_delivery.FACT_NAME)):
            raise ValueError('Final W scientific evidence differs from its seal')
        worker_delivery.validate(root,job,native_record,inventory=inventory,source_attempt=intent.get('attempt',0))
    if pending_executions is not None:
        from .execution_resume import verify_pending_set
        verify_pending_set(root,seal)
    from . import formal_review
    if not job.get('formal_review'):
        formal_review.validate_seal(root,job,value,seal)
    from . import accepted_prefix
    pending_public=accepted_prefix.prepare_node(root,job,value,seal,inventory=inventory)
    write(record / 'result-identity.json', seal)
    accepted_prefix.commit_node_from_facts(root,pending_public,base=inventory.base,head=inventory.head,seal=seal)
    return projected


def _execution_raw(root, step):
    from . import execution, originals
    if originals.inherited(root, step):
        return originals.source_raw(originals.node(root, step))
    return execution.raw(root, step)
