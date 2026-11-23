"""Stopped W fragment originals and a bounded resume brief; no execution grants.

The scientific stage remains the original job. This module neither seals that
stage nor starts a native turn, queries adapters, or updates scientific counters.
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from . import configuration_updates
from . import contracts as c, execution, history
from .output_repair import OutputRepairRequired

VERSION = 1
MAX_BYTES = 64_000
MAX_BRIEF_BYTES = 16384
NEW_BRIEF_BYTES = 8192
MAX_MATERIALS = 128
NATIVE_ORIGINALS = ('native-intent.json', 'native-outcome.json', 'usage.json',
                    'science-output.json', 'experiment-config.json', 'work-evidence.json')


def policy(value, *, frozen=False):
    if (not isinstance(value, dict) or set(value) - {'context', 'max_context_windows', 'context_handoff_version'} or 'context' not in value
            or value['context'] not in {'same_session', 'new_context'}):
        raise ValueError('W fragments require one explicit same_session or new_context strategy')
    if 'max_context_windows' in value and (type(value['max_context_windows']) is not int
            or value['max_context_windows'] not in (1, 2)):
        raise ValueError('W context windows must be 1 or 2')
    if frozen or 'context_handoff_version' in value:
        if (type(value.get('context_handoff_version')) is not int
                or value['context_handoff_version'] != 2):
            raise ValueError('Current W fragments require context handoff version 2')
    return dict(value)


def enabled(root, job):
    return enabled_for_policy(job,settings=configuration_updates.for_job(root,job))


def ordinary_worker(job):
    return (job['role'] == 'W' and not job.get('formal_review')
            and not job.get('final_only') and not job.get('final_report')
            and job.get('purpose') != 'closeout')


def enabled_for_policy(job,*,settings):
    value = settings.get('worker_fragment_policy')
    if value is None or not ordinary_worker(job):
        return False
    policy(value, frozen=True)
    return True


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def _binding(root, job, record):
    root, record = Path(root), Path(record)
    if root.resolve() != root or record.resolve() != record:
        raise ValueError('Fragment originals require exact instance paths')
    path = c.regular(root / 'jobs' / f'{job["step"]:03d}.json')
    if job.get('role') != 'W' or c.read(path) != c.job_record(job):
        raise ValueError('Fragment must bind the exact original W scientific job')
    chain = execution.records(root, job['step'])
    if record not in chain:
        raise ValueError('Fragment must name an accepted original native attempt')
    intent = c.read(c.regular(record / 'native-intent.json'))
    digest = c.record_ref(path)
    if intent.get('task_ref') != digest:
        raise ValueError('Fragment native intent changed its scientific job')
    return dict(step=job['step'], attempt=chain.index(record), job_ref=digest,
                stage_owner=digest, record=record.relative_to(root).as_posix())


def _binding_for_inventory(root,job,record,inventory):
    c._inventory_identity(root,job['step'],inventory)
    if job!=inventory.job or record!=inventory.record or job.get('role')!='W':
        raise ValueError('Fragment must bind the exact original W scientific job')
    return dict(step=job['step'],attempt=inventory.attempt,job_ref=inventory.task_ref,
        stage_owner=inventory.task_ref,record=record.relative_to(root).as_posix())


def _science_for_inventory(root,originals,inventory):
    row=next((item for item in originals if Path(item['path']).name=='science-output.json'),None)
    if row is None:return dict(status='missing',diagnostic='missing_output'),None
    receipt=inventory.native_outcome
    if not isinstance(receipt,dict) or receipt.get('raw_ref')!=dict(path=str(Path(root)/row['path']),size_bytes=row['size_bytes']):
        return dict(status='unverified',diagnostic='unbound_final_output'),None
    if inventory.science_error is not None:
        return dict(status='invalid',diagnostic=inventory.science_error.code),None
    return dict(status='present',diagnostic=None),inventory.payload


def _capture(root, job, record, *, inventory):
    """Reference this stopped attempt and already-sealed terminal outputs.

    The caller must first establish that this attempt's native originals have
    stopped being written. Unknown usage or cleanup can be preserved after that
    boundary; an unknown outcome alone never establishes it. This reference API
    must not capture a live runner. Live observations remain in feedback instead.

    Repeated capture returns the prior verified checkpoint. Mutable drafts remain
    owned by later fragments and are never turned into a checkpoint snapshot.
    Managed call identity and candidate facts stay in their existing receipts.
    """
    root, record = Path(root), Path(record)
    binding = _binding_for_inventory(root,job,record,inventory)
    from . import worker_delivery, experiments
    destination = record / 'checkpoint.json'
    if destination.exists() or destination.is_symlink():
        return _validate(root, job, record,inventory=inventory)
    originals, missing = [], []
    for name in NATIVE_ORIGINALS:
        path = record / name
        if not path.exists() and not path.is_symlink():
            missing.append(name)
            continue
        original = c.regular(path)
        if original.stat().st_mode & 0o777 != 0o400:original.chmod(0o400)
        originals.append(dict(experiments.proof(original),path=original.relative_to(root).as_posix()))
    science, payload = _science_for_inventory(root,originals,inventory)
    work = c.workspace(root, job['step'])
    materials = []
    try:
        for call in history.managed_calls(inventory):
            accepted=inventory.managed_call_metadata[call['call_id']]['accepted']
            attempt=accepted.get('native_attempt')
            if not isinstance(attempt,dict) or type(attempt.get('number')) is not int:
                raise history.ObserverIntegrityError('Checkpoint output has no exact accepted native attempt')
            if attempt['number']>binding['attempt'] or call['status'] not in {'known_success','known_failed'}:continue
            outputs=history.scientific_outputs(inventory,call)
            for output in outputs:
                history._validate_proof(root,output)
                row=dict(source=str(root/output['snapshot']),
                    path=c.managed_material_path(job,call['call_id'],output['name']),
                    size_bytes=output['size_bytes'])
                materials.append(dict(name=c.material_name(work,row),
                    original={key:value for key,value in output.items() if key!='name'}))
        material_status, material_diagnostic = 'observed', None
    except (history.ObserverIntegrityError,experiments.IntegrityError):
        raise
    except (OSError,ValueError) as error:
        # Output capacity or unsafe deliverables cannot erase native originals.
        # No missing/unsafe file is presented as a successfully retained result.
        materials = []
        material_status, material_diagnostic = 'unavailable', str(error)[:256]
    value = dict(version=VERSION, binding=binding, originals=originals,
                 missing_native_originals=missing, science=science, materials=materials,
                 material_status=material_status, material_diagnostic=material_diagnostic,
                 omitted_materials=0,
                 scope='Stopped native originals and sealed terminal outputs only; mutable drafts are not retained. Not a stage seal, scientific qualification or restart permission.')
    value['resume_brief']=_make_brief(job,value,science=payload,execution_view=inventory.execution_fact_view,
        research_note_view=inventory.research_note_view)
    c.write(destination, value)
    destination.chmod(0o400)
    return _validate_value(root,job,record,value,inventory=inventory)


def _validate(root, job, record, *, inventory):
    """Verify this stopped attempt and saved originals without reading drafts."""
    root, record = Path(root), Path(record)
    value = c.read(c.regular(record / 'checkpoint.json'))
    return _validate_value(root,job,record,value,inventory=inventory)


def _validate_value(root,job,record,value,*,inventory):
    from . import experiments
    if value.get('version') != VERSION or value.get('binding') != _binding_for_inventory(root,job,record,inventory):
        raise ValueError('Fragment checkpoint binding changed')
    for row in value['originals']:
        path = root / row['path']
        if path.parent != record or path.name not in NATIVE_ORIGINALS:
            raise ValueError('Fragment native original changed')
        actual=experiments.proof(c.regular(path))
        if any(actual[key]!=row.get(key) for key in ('size_bytes','file_stat')):
            raise ValueError('Fragment native original changed')
    expected, _ = _science_for_inventory(root,value['originals'],inventory)
    if value['science'] != expected:
        raise ValueError('Fragment scientific output diagnosis changed')
    for row in value['materials']:
        original = row['original']
        if original['retention'] == 'archived':
            history._validate_proof(root,original)
    # The existing scientific name carries the exact original call selection.
    # Validate only those calls; a later or unrelated call cannot rewrite this
    # checkpoint's necessary terminal controls or become a new execution.
    selected={}
    for row in value['materials']:
        name=Path(row['name']);parts=name.parts
        if (len(parts)>=4 and parts[0]=='experiments' and parts[2]=='artifacts'
                and '..' not in parts and name.as_posix()==row['name']):
            selected.setdefault(parts[1],[]).append(row)
    calls=history.managed_calls(inventory,call_ids=list(selected)) if selected else []
    for call in calls:
        accepted=inventory.managed_call_metadata[call['call_id']]['accepted']
        attempt=accepted.get('native_attempt')
        if (not isinstance(attempt,dict) or type(attempt.get('number')) is not int
                or attempt['number']>value['binding']['attempt'] or call['status'] not in {'known_success','known_failed'}):
            raise ValueError('Fragment terminal output lost its original native attempt')
        outputs=history.scientific_outputs(inventory,call)
        for row in selected[call['call_id']]:
            name=row['name'].split('/',3)[3]
            matches=[output for output in outputs if output['name']==name]
            if len(matches)!=1:
                raise ValueError('Fragment terminal output differs from its saved original')
            current={key:item for key,item in matches[0].items() if key!='name'}
            saved=row['original']
            changed=(current!=saved if 'file_stat' in saved else current['size_bytes']!=saved['size_bytes'])
            if changed:
                raise ValueError('Fragment terminal output differs from its saved original')
    return value


def validate(root,job,record,*,inventory):
    if record!=inventory.record or job!=inventory.job:
        raise ValueError('Checkpoint belongs to another accepted inventory')
    return inventory.checkpoint


def _clip(value, limit):
    data = value.encode('utf-8')
    return data[:limit].decode('utf-8', errors='ignore'), len(data) > limit


def end_stage(root, job, record, reason, *, inventory, work_exit=None, public_error=None):
    """Record why control ended this stage without rewriting scientific bytes."""
    from .protocol import require_current
    require_current(root,job)
    root, record = Path(root), Path(record)
    saved = validate(root, job, record,inventory=inventory)
    value = dict(version=VERSION, binding=saved['binding'], reason=reason,
                 checkpoint_ref=c.record_ref(record / 'checkpoint.json'),
                 raw_ref=c.file_ref(c.regular(record / 'science-output.json')),
                 **(dict(work_exit=work_exit) if work_exit is not None else {}),
                 **(dict(public_error=public_error) if public_error is not None else {}))
    _validate_public_error(value)
    path = record / 'stage-end.json'
    if path.exists() or path.is_symlink():
        if inventory.stage_end != value:
            raise ValueError('Scientific stage ending changed its original control reason')
    else:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 128:
            raise ValueError('Stage ending requires a bounded control reason')
        c.write(path, value)
        path.chmod(0o400)
    inventory.stage_end=value
    return value


def _validate_public_error(value):
    error=value.get('public_error')
    if error is None:return
    allowed={'call_id','code','diagnostic','returncode','signal','timed_out','terminal_observed',
        'cleanup_confirmed','transport_complete','cleanup','diagnostic_truncated'}
    if (not isinstance(error,dict) or not {'call_id','code','diagnostic'}<=set(error) or set(error)-allowed
            or any(not isinstance(error.get(key),str) or not error[key].strip()
                for key in ('call_id','code','diagnostic'))
            or any(type(error[key]) is not int for key in ('returncode','signal') if key in error)
            or any(type(error[key]) is not bool for key in ('timed_out','terminal_observed',
                'cleanup_confirmed','transport_complete','diagnostic_truncated') if key in error)
            or 'cleanup' in error and error['cleanup'] not in {'observed_group_cleaned','cleanup_unknown','unknown'}
            or len(_bytes(error))>4096):
        raise ValueError('Scientific stage ending lost its exact public execution error')


def stage_end(root, job, record):
    root, record = Path(root), Path(record)
    value = c.read(c.regular(record / 'stage-end.json'))
    return validate_stage_end_from_facts(value,binding=_binding(root,job,record),
        checkpoint_ref=c.record_ref(c.regular(record/'checkpoint.json')),
        raw_ref=c.file_ref(c.regular(record/'science-output.json')))


def validate_stage_end_from_facts(value,*,binding,checkpoint_ref,raw_ref):
    """Validate the ending at its owner's already-accepted native cutoff."""
    if (value.get('version') != VERSION or value.get('binding') != binding
            or value.get('checkpoint_ref') != checkpoint_ref
            or value.get('raw_ref') != raw_ref
            or not isinstance(value.get('reason'), str) or not value['reason'].strip() or len(value['reason']) > 128):
        raise ValueError('Scientific stage ending differs from its exact fragment originals')
    _validate_public_error(value)
    return value


def _make_brief(job, value, *, science, execution_view,research_note_view=None):
    """Freeze the bounded public preview at the producer's accepted cutoff."""
    from . import execution_facts, research_notes, research_memory
    result = dict(version=1, execution_facts=deepcopy(execution_view), task='science-task.json', science_status=value['science']['status'], scientific_summary=None,
                  current_understanding=None, limitations=[], omitted_limitations=0, direct_files=[],
                  omitted_files=value['omitted_materials'], truncated=False,
                  material_status=value['material_status'],
                  missing_native_originals=value['missing_native_originals'],
                  original_access='science-task.json retains sealed parents and lineage originals; the stopped output is not mounted.',
                  scope='Unsealed fragment preview; original task and permissions remain binding.')
    if (isinstance(research_note_view,dict) and isinstance(research_note_view.get('notes'),list)
            and type(research_note_view.get('omitted_rows')) is int):
        try:
            if len(_bytes(research_note_view))<=MAX_BRIEF_BYTES:
                result['research_notes']=deepcopy(research_note_view)
        except (TypeError,ValueError,OverflowError):pass
    # This output has not been sealed into public memory. Its authored rows are
    # carried as written, labelled once as unverified; they never become
    # accepted scientific originals here.
    memory=(science or {}).get('research_memory')
    preview=research_memory.preview(science,memory=memory if isinstance(memory,dict) else None,
        source=dict(source_step=job['step'],source_role=job['role'],attempt=value['binding']['attempt'],
            task='science-task.json'))
    if isinstance(memory,dict):
        preview['memory_scope']='Unsealed W memory; candidate, clue and evidence references are unverified.'
    if science is not None:result['stage_intent']=science['stage_intent']
    plan=job.get('history',{}).get('view',{}).get('mechanisms',{}).get('unfinished_plan')
    if plan is not None and isinstance(plan.get('index'),str) and len(plan['index'].encode())<=512:
        result['unfinished_mechanisms']=dict(count=plan['remaining_count'],index=plan['index'],
            interpretation='Unconsumed opportunities; scientific test coverage remains unknown. Read the index for all entries.')
    files=[]
    for row in value['materials']:
        parts=row['name'].split('/',3)
        if (len(parts)==4 and parts[0]=='experiments' and parts[2]=='artifacts'
                and parts[3] in {'result.json','execution-logs/stdout.txt','execution-logs/stderr.txt'}):
            continue
        files.append(dict(name=row['name'],name_truncated=False,retention=row['original']['retention']))
    # Select against the complete written packet. Scientific claims are atomic;
    # an excerpt cannot shed its scope or limitations to make room for itself.
    view=result['execution_facts']
    notes=result.get('research_notes')
    calls=view.get('calls',[])
    if len(_bytes(dict(result,**preview)))>NEW_BRIEF_BYTES:
        calls=execution_facts.compact_rows(calls)
        view=dict(view,calls=calls)
    note_rows=notes.get('notes',[]) if isinstance(notes,dict) else []
    claims=research_memory.preview_rows(preview)
    candidates=([('calls',row) for row in calls]+[('claims',row) for row in claims]
        +[('notes',row) for row in note_rows]+[('files',row) for row in files])
    def build(selected):
        packet=dict(result,execution_facts=execution_facts.with_rows(view,
            [row for kind,row in selected if kind=='calls']))
        if isinstance(notes,dict):
            packet['research_notes']=research_notes.with_rows(notes,
                [row for kind,row in selected if kind=='notes'])
        packet.update(research_memory.with_preview_rows(preview,
            [row for kind,row in selected if kind=='claims']))
        packet['direct_files']=[row for kind,row in selected if kind=='files']
        packet['omitted_files']=value['omitted_materials']+len(value['materials'])-len(packet['direct_files'])
        packet['truncated']=result['truncated'] or len(selected)<len(candidates) or packet['omitted_files']>0
        return packet
    if len(_bytes(build([]))) > NEW_BRIEF_BYTES:
        result.pop('unfinished_mechanisms',None)
    if len(_bytes(build([]))) > NEW_BRIEF_BYTES:
        result=dict(version=1,task='science-task.json',science_status=value['science']['status'],
            material_status=value['material_status'],missing_native_originals=value['missing_native_originals'],
            scope='Unsealed fragment preview; original task and permissions remain binding.',
            omitted_files=len(value['materials'])+value['omitted_materials'],
            omitted_limitations=len(science['limitations']) if science is not None else None,
            truncated=True,interpretation='Author claims and execution facts do not grant scientific qualification or execution permission.')
    for envelope in (notes,view):
        if not isinstance(envelope,dict):continue
        for field in ('unavailable_notes','navigation'):
            while len(_bytes(build([])))>NEW_BRIEF_BYTES and envelope.get(field):
                envelope[field]=envelope[field][:-1]
    unresolved=execution_facts.PENDING_EXECUTION_STATES|{'unknown'}
    order=execution_facts.priority_indices(calls)
    unresolved_indices=[index for index in order if calls[index]['status'] in unresolved]
    # The preferred new envelope must not crowd out original-call identity or
    # reconciliation. Saved envelopes keep the older read-acceptance bound.
    required=build([candidates[index] for index in unresolved_indices])
    max_bytes=min(MAX_BRIEF_BYTES,max(NEW_BRIEF_BYTES,len(_bytes(required))))
    priority=(unresolved_indices
        +list(range(len(calls),len(calls)+len(claims)))
        +list(range(len(calls)+len(claims)+len(note_rows),len(candidates)))
        +[len(calls)+len(claims)+index for index in execution_facts.head_tail_indices(len(note_rows))]
        +[index for index in order if calls[index]['status'] not in unresolved])
    return execution_facts.fit_rows(candidates,priority=priority,build=build,max_bytes=max_bytes)



def brief(*, checkpoint):
    """Consume a previously accepted checkpoint; never reopen its science."""
    from . import execution_facts
    saved=checkpoint.get('resume_brief')
    if isinstance(saved,dict) and saved.get('version')==1:
        try:
            if len(_bytes(saved))<=MAX_BRIEF_BYTES:return deepcopy(saved)
        except (ValueError,TypeError,OverflowError):
            pass
    return dict(version=1,task='science-task.json',science_status='unavailable',
        execution_facts=execution_facts.unavailable(scope=dict(kind='accepted_sources',node='current')),
        diagnostic='resume_brief_unavailable',
        interpretation='Original task, permissions and original-call reconciliation remain binding.')


def disposition(science, *, review_requested=False):
    """Interpret explicit W intent; host cadence can seal a partial W handoff.

    This internal seam is enabled by the final U3 schema, not a protocol upgrade
    or alternate execution contract by itself.
    """
    if science is None:
        return 'repair'
    intent = science.get('stage_intent')
    if intent not in {'continue','handoff','revise_h','review','extract','decision'}:
        raise OutputRepairRequired('stage_intent_invalid', 'Use continue, handoff, revise_h, review, extract (when allowed) or decision for the exact intended route.')
    return ('handoff' if review_requested and intent=='continue' else intent)
