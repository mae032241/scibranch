"""Stopped W fragment originals and a bounded resume brief; no execution grants.

The scientific stage remains the original job. This module neither seals that
stage nor starts a native turn, queries adapters, or updates scientific counters.
"""
from __future__ import annotations

import json
import hashlib
from copy import deepcopy
from pathlib import Path

from . import configuration_updates
from . import contracts as c, execution, history
from .output_repair import OutputRepairRequired

VERSION = 1
MAX_BYTES = 64_000
MAX_BRIEF_BYTES = 16384
NEW_BRIEF_BYTES = 8192
COMPACT_BRIEF_BYTES = 5500
MAX_RESUME_DETAILS_BYTES = 64_000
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
    details={}
    value['resume_brief']=_make_brief(job,value,science=payload,execution_view=inventory.execution_fact_view,
        research_note_view=inventory.research_note_view,details=details)
    if details:value['resume_details']=details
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
    resume(checkpoint=value)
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


def _brief_preview(value):
    """Drop only absent preview slots, never unknown execution coverage or zeros."""
    result=deepcopy(value)
    for field,omitted in (('scientific_summary','omitted_summary'),
            ('current_understanding','omitted_understanding'),('question','omitted_question'),
            ('next_step','omitted_next_step'),('candidates','omitted_candidates'),
            ('clues','omitted_clues'),('limitations','omitted_limitations'),
            ('update_diagnostics','omitted_update_diagnostics'),('diagnostics','omitted_diagnostics')):
        if result.get(field) in (None,[], ''):
            result.pop(field,None)
            if result.get(omitted)==0:result.pop(omitted,None)
    for field in ('memory_source','update_source'):
        if result.get(field) is None:result.pop(field,None)
    return result


def _empty_notes(value):
    """Only a positively complete, clean empty note view can disappear."""
    return (value.get('notes')==[] and value.get('note_count')==0
        and value.get('omitted_rows')==0 and value.get('unavailable_note_count')==0
        and value.get('unavailable_notes')==[] and not value.get('diagnostics')
        and value.get('coverage')=='accepted_scope'
        and value.get('revision_coverage')=='complete' and not value.get('diagnostic'))


def _make_brief(job, value, *, science, execution_view,research_note_view=None,details=None):
    """Freeze the bounded public preview at the producer's accepted cutoff."""
    from . import execution_facts, research_notes, research_memory
    result = dict(version=1, task='science-task.json', science_status=value['science']['status'],
                  material_status=value['material_status'],
                  original_access='science-task.json retains sealed originals; the stopped output is not mounted.',
                  scope='Unsealed fragment preview; original task and permissions remain binding.')
    if value['missing_native_originals']:
        result['missing_native_originals']=value['missing_native_originals']
    if value.get('material_diagnostic'):
        result['material_diagnostic']='retained_materials_unavailable'
    notes=None
    if (isinstance(research_note_view,dict) and isinstance(research_note_view.get('notes'),list)
            and (type(research_note_view.get('omitted_rows')) is int
                or research_note_view.get('omitted_rows') is None)):
        try:
            if not _empty_notes(research_note_view):
                notes=deepcopy(research_note_view)
                if len(_bytes(notes))>MAX_BRIEF_BYTES:
                    omitted=notes.get('omitted_rows')
                    notes={key:deepcopy(notes[key]) for key in ('version','scope','note_count',
                        'coverage','revision_coverage','unavailable_note_count') if key in notes}
                    notes.update(notes=[],omitted_rows=(omitted+len(research_note_view['notes'])
                        if omitted is not None else None),diagnostic='research_note_preview_exceeds_limit')
        except (TypeError,ValueError,OverflowError):
            notes=dict(version=1,notes=[],note_count=None,omitted_rows=None,
                coverage='unknown',revision_coverage='partial',diagnostic='research_note_preview_invalid')
    # Unsealed authored units retain their whole scope and caveats. Their
    # references are not promoted to accepted scientific originals here.
    memory=(science or {}).get('research_memory')
    preview=research_memory.preview(science,memory=memory if isinstance(memory,dict) else None,
        source=dict(source_step=job['step'],source_role=job['role'],attempt=value['binding']['attempt'],
            task='science-task.json'),accepted=False)
    if isinstance(memory,dict):
        preview['memory_scope']='Unsealed W memory; candidate, clue and evidence references are unverified.'
    if science is not None:result['stage_intent']=science['stage_intent']
    mechanisms=job.get('history',{}).get('view',{}).get('mechanisms',{})
    plan=mechanisms.get('unfinished_plan') or {}
    # The current producer's catalog is an actual material page. Legacy node
    # indexes did not promise an opportunity listing, so do not advertise them.
    catalog=mechanisms.get('catalog') or {}
    index=catalog.get('path')
    if (isinstance(index,str) and index==mechanisms.get('index')
            and execution_facts._locator(index) is not None):
        result['unfinished_mechanisms']=dict(count=plan.get('remaining_count'),index=index,
            coverage='Unconsumed opportunities; scientific test coverage remains unknown.')
    elif plan.get('remaining'):
        result['unfinished_mechanisms']=dict(count=plan.get('remaining_count'),
            remaining=deepcopy(plan['remaining']),omitted_count=plan.get('omitted_count'),
            coverage='Unconsumed opportunities; scientific test coverage remains unknown.')
    files=[]
    for row in value['materials']:
        parts=row['name'].split('/',3)
        if (len(parts)==4 and parts[0]=='experiments' and parts[2]=='artifacts'
                and parts[3] in {'result.json','execution-logs/stdout.txt','execution-logs/stderr.txt'}):
            continue
        entry=dict(name=row['name'],name_truncated=False,retention=row['original']['retention'])
        original=row['original'].get('snapshot')
        prefix=f'project/nodes/{job["step"]:03d}/work/'
        if isinstance(original,str) and original.startswith(prefix):
            path='work/'+original[len(prefix):]
            if execution_facts._locator(path) is not None:entry['path']=path
        elif execution_facts._locator(row['name']) is not None:
            entry['path']=row['name']
        files.append(entry)
    # An explicit authored evidence reference selects its exact already-bound
    # material before incidental outputs; a matching basename is insufficient.
    references=list(dict.fromkeys(item['ref'] for field in ('clues','candidates')
        for row in research_memory.rows(memory,field) if isinstance(row,dict)
        for item in research_memory.rows(row,'evidence') if isinstance(item,dict)
        and isinstance(item.get('ref'),str)))
    files.sort(key=lambda row:(row.get('path') is None,
        references.index(row['path']) if row.get('path') in references else len(references)))
    retained_entry=files[:1] if files and files[0].get('path') else []
    files=files[len(retained_entry):]
    view=deepcopy(execution_view)
    calls=view.get('calls',[])
    if len(_bytes(dict(result,execution_facts=view,**_brief_preview(preview))))>NEW_BRIEF_BYTES:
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
            selected_notes=[row for kind,row in selected if kind=='notes']
            packet['research_notes']=(research_notes.with_rows(notes,selected_notes)
                if notes.get('omitted_rows') is not None else dict(notes,notes=selected_notes))
        packet.update(_brief_preview(research_memory.with_preview_rows(preview,
            [row for kind,row in selected if kind=='claims'])))
        selected_files=retained_entry+[row for kind,row in selected if kind=='files']
        if selected_files:packet['direct_files']=selected_files
        packet['omitted_files']=value['omitted_materials']+len(value['materials'])-len(selected_files)
        packet['truncated']=len(selected)<len(candidates) or packet['omitted_files']>0
        return packet
    if len(_bytes(build([]))) > NEW_BRIEF_BYTES:
        result.pop('unfinished_mechanisms',None)
    if len(_bytes(build([]))) > NEW_BRIEF_BYTES:
        result=dict(version=1,task='science-task.json',science_status=value['science']['status'],
            material_status=value['material_status'],
            original_access='science-task.json',
            scope='Unsealed fragment preview; original task and permissions remain binding.')
        if value['missing_native_originals']:
            result['missing_native_originals']=value['missing_native_originals']
    for envelope in (notes,view):
        if not isinstance(envelope,dict):continue
        for field in ('unavailable_notes','navigation'):
            while len(_bytes(build([])))>NEW_BRIEF_BYTES and envelope.get(field):
                envelope[field]=envelope[field][:-1]
    unresolved=execution_facts.PENDING_EXECUTION_STATES|{'unknown'}
    order=execution_facts.priority_indices(calls)
    unresolved_indices=[index for index in order if calls[index]['status'] in unresolved]
    # Exact original-call identity and reconciliation can use the historical
    # acceptance bound; ordinary previews keep their existing 8 KiB target.
    required=build([candidates[index] for index in unresolved_indices])
    max_bytes=min(MAX_BRIEF_BYTES,max(NEW_BRIEF_BYTES,len(_bytes(required))))
    file_start=len(calls)+len(claims)+len(note_rows)
    # A readable retained entry is already reserved in the envelope. Otherwise
    # retain one logical material choice before optional whole authored units.
    first_file=[file_start] if files and not retained_entry else []
    priority=(unresolved_indices+first_file
        +list(range(len(calls),len(calls)+len(claims)))
        +list(range(file_start+len(first_file),len(candidates)))
        +[len(calls)+len(claims)+index for index in execution_facts.head_tail_indices(len(note_rows))]
        +[index for index in order if calls[index]['status'] not in unresolved])
    packet=execution_facts.fit_rows(candidates,priority=priority,build=build,max_bytes=max_bytes)
    omitted_claims=any(packet.get('omitted_'+field,0) for field in
        ('summary','understanding','question','next_step','clues','candidates','diagnostics','update_diagnostics'))
    if (details is None or len(_bytes(packet))<=COMPACT_BRIEF_BYTES and not omitted_claims
            or len(_bytes(required))>COMPACT_BRIEF_BYTES):
        return packet
    # Only overflow receives a second public page, containing displaced whole
    # authored units. The ordinary first read never repeats the full output.
    path=f'work/science-resume-details-W{job["step"]:03d}-a{value["binding"]["attempt"]:03d}.json'
    result['details']=dict(path=path,size_bytes=MAX_RESUME_DETAILS_BYTES,sha256='0'*64)
    if len(_bytes(build([])))>COMPACT_BRIEF_BYTES:
        return packet
    compact=execution_facts.fit_rows(candidates,priority=priority,build=build,
        max_bytes=COMPACT_BRIEF_BYTES)
    kept=research_memory.preview_rows(dict(preview,**{key:compact.get(key)
        for key in ('scientific_summary','current_understanding','question','next_step')},
        clues=compact.get('clues',[]),candidates=compact.get('candidates',[]),
        update_diagnostics=compact.get('update_diagnostics',[]),diagnostics=compact.get('diagnostics',[])))
    # _brief_preview removes empty scalar slots without counting an omission.
    # They were selected, so their absence is not displaced authored content.
    for field,kind,omitted in (('scientific_summary','summary','omitted_summary'),
            ('current_understanding','understanding','omitted_understanding'),
            ('question','question','omitted_question'),('next_step','next_step','omitted_next_step')):
        if preview.get(field)=='' and compact.get(omitted,0)==0:kept.append((kind,''))
    # Equal authored rows are still separate occurrences. Consume each retained
    # occurrence once, rather than turning membership into deduplication.
    remaining=list(kept);displaced=[]
    for row in claims:
        if row in remaining:remaining.remove(row)
        else:displaced.append(row)
    if not displaced:
        compact.pop('details',None)
        return compact
    page=dict(version=1,source=deepcopy(preview['source']),
        scope='Unsealed authored claims displaced from the resume brief; references remain unverified.',
        claims=[dict(kind=kind,value=deepcopy(row)) for kind,row in displaced])
    if any(kind in {'summary','understanding'} for kind,_ in displaced):
        page['limitations']=deepcopy(preview['limitations'])
    raw=_bytes(page)
    if len(raw)>MAX_RESUME_DETAILS_BYTES:
        return packet
    compact['details']=dict(path=path,size_bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    details.update(page)
    return compact


def resume_parts(value):
    """Validate one frozen native envelope; return public publishable views."""
    if not isinstance(value,dict):raise ValueError('Resume envelope is unavailable')
    if value.get('version')==1:
        if len(_bytes(value))>MAX_BRIEF_BYTES or 'details' in value:
            raise ValueError('Resume brief exceeds its bound or lost its detail page')
        return deepcopy(value),None
    if value.get('version')!=2 or set(value)!={'version','brief','details'}:
        raise ValueError('Resume envelope shape changed')
    brief,page=value['brief'],value['details']
    if (not isinstance(brief,dict) or brief.get('version')!=1
            or len(_bytes(brief))>MAX_BRIEF_BYTES or not isinstance(page,dict)
            or set(page)-{'version','source','scope','claims','limitations'}
            or page.get('version')!=1 or not isinstance(page.get('claims'),list) or not page['claims']):
        raise ValueError('Resume detail page shape changed')
    source=page.get('source') or {}
    if (not isinstance(source,dict) or set(source)!={'source_step','source_role','attempt','task'}
            or source.get('source_role')!='W' or source.get('task')!='science-task.json'):
        raise ValueError('Resume detail page source shape changed')
    step,attempt=source.get('source_step'),source.get('attempt')
    if type(step) is not int or step<1 or type(attempt) is not int or attempt<0:
        raise ValueError('Resume detail page lost its stopped source')
    ref=brief.get('details');raw=_bytes(page)
    expected=dict(path=f'work/science-resume-details-W{step:03d}-a{attempt:03d}.json',
        size_bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    if len(raw)>MAX_RESUME_DETAILS_BYTES or ref!=expected or brief.get('source')!=source:
        raise ValueError('Resume detail page differs from its frozen brief')
    return deepcopy(brief),deepcopy(page)


def resume(*,checkpoint):
    """Freeze one native input; legacy checkpoints retain their exact v1 view."""
    public=brief(checkpoint=checkpoint)
    details=checkpoint.get('resume_details')
    if details is None:return public
    envelope=dict(version=2,brief=public,details=deepcopy(details))
    resume_parts(envelope)
    return envelope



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
