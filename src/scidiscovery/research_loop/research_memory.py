"""Pure projections of W-selected scientific memory and experiment purposes.

The existing publisher supplies accepted identities and writes the navigation.
This module never loads evidence, chooses candidates, or grants permissions.
"""
from __future__ import annotations

import copy
import json
import posixpath
import re

NAVIGATION_SCOPE=('Authored navigation; linked originals retain complete claims and limitations. '
    'Consultation is not a completed A assessment. No ranking, execution permission or qualification.')
_COMPACT_NAVIGATION_SCOPE='Authored excerpts; see originals for full claims and limitations.'
MAX_RETAINED_NEGATIVES=16
MAX_MERGED_CLUES=32


def _navigation_paths(research):
    """Only control-defined locator slots; authored prose is never traversed."""
    for field in ('latest_w','latest_h','latest_assessment','latest_consultation_a','current_author','previous'):
        row=research.get(field)
        if not isinstance(row,dict):continue
        for key in ('science','original'):
            if isinstance(row.get(key),str):yield row,key
        result=row.get('scientific_result')
        if isinstance(result,dict) and isinstance(result.get('path'),str):yield result,'path'
    if isinstance(research.get('candidates'),str):yield research,'candidates'


def compact_navigation(research):
    """Share exact navigation prefixes without shortening scientific claims."""
    result=copy.deepcopy(research)
    paths=list(_navigation_paths(result))
    if not paths:return result
    originals=[row[key] for row,key in paths]
    if all(path.startswith('inputs/history/nodes/') for path in originals):
        base=posixpath.commonpath([posixpath.dirname(path) for path in originals])+'/'
        if base.startswith('inputs/history/nodes/'):
            result['navigation_base']=base
            for row,key in paths:row[key]=row[key][len(base):]
            if result.get('scope')==NAVIGATION_SCOPE:result['scope']=_COMPACT_NAVIGATION_SCOPE
            excerpts=[]
            roles=dict(latest_w='W',latest_h='H',latest_assessment='A',latest_consultation_a='A')
            for field,role in roles.items():
                row=result.get(field)
                if not isinstance(row,dict):continue
                defaults=dict(summary_truncated=False,limitations_truncated=False,limitations_omitted_count=0,limitations=[])
                if row.get('source_role')==role and all(key in row for key in defaults):
                    excerpts.append(field);row.pop('source_role')
                    for key,value in defaults.items():
                        if row[key]==value:row.pop(key)
                locator=row.get('scientific_result')
                if locator==dict(path=row.get('science'),pointer='/scientific_result'):
                    row['scientific_result']='/scientific_result'
            if excerpts:result['excerpt_defaults']=excerpts
            for field in ('current_author','previous'):
                source=result.get(field)
                if not isinstance(source,dict):continue
                for name,role in roles.items():
                    row=result.get(name)
                    if isinstance(row,dict) and source==dict(source_step=row.get('source_step'),
                            source_role=role,science=row.get('science'),original=row.get('original')):
                        result.pop(field);result[field+'_ref']=dict(pointer='/'+name);break
    return result


def expand_navigation(research):
    result=copy.deepcopy(research)
    base=result.pop('navigation_base',None)
    if base is None:return result
    if (not isinstance(base,str) or not base.startswith('inputs/history/nodes/') or not base.endswith('/')
            or any(part in ('.','..','') for part in base[:-1].split('/'))):
        raise ValueError('Exact research navigation base required')
    if result.get('scope')==_COMPACT_NAVIGATION_SCOPE:result['scope']=NAVIGATION_SCOPE
    for row,key in _navigation_paths(result):
        path=row[key]
        if path.startswith('inputs/history/'):continue
        if path.startswith('/') or any(part in ('.','..','') for part in path.split('/')):
            raise ValueError('Exact relative research navigation required')
        row[key]=base+path
    roles=dict(latest_w='W',latest_h='H',latest_assessment='A',latest_consultation_a='A')
    for field in result.pop('excerpt_defaults',[]):
        if field not in roles or not isinstance(result.get(field),dict):
            raise ValueError('Exact research excerpt defaults required')
        row=result[field]
        for key,value in dict(source_role=roles[field],summary_truncated=False,limitations_truncated=False,
                limitations_omitted_count=0,limitations=[]).items():row.setdefault(key,value)
    for name in roles:
        row=result.get(name)
        if isinstance(row,dict) and row.get('scientific_result')=='/scientific_result':
            row['scientific_result']=dict(path=row['science'],pointer='/scientific_result')
    for field in ('current_author','previous'):
        ref=result.pop(field+'_ref',None)
        if ref is None:continue
        if (field in result or not isinstance(ref,dict) or set(ref)!={'pointer'}
                or ref['pointer'] not in {'/'+name for name in roles}):
            raise ValueError('Exact local research author pointer required')
        source=result.get(ref['pointer'][1:])
        if not isinstance(source,dict):raise ValueError('Research author pointer is unavailable')
        result[field]={key:copy.deepcopy(source[key]) for key in ('source_step','source_role','science','original')}
    return result


def publication_bytes(research):
    """The research publisher and manifest share these exact public bytes."""
    return (json.dumps(research,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode()


def compact(memory):
    """Encode one snapshot; relative evidence stays directly usable with its base."""
    result=copy.deepcopy(memory)
    result['format']='compact-v1'
    source=result.get('source')
    evidence=[]
    for field in ('candidates','clues','retained_negatives'):
        for row in rows(result,field):
            origin=row.get('source')
            if isinstance(origin,dict) and 'pointer' in origin and {key:value for key,value in origin.items() if key!='pointer'}==source:
                row['pointer']=origin['pointer'];row.pop('source')
            evidence.extend(item for item in row.get('evidence',[]) if isinstance(item.get('ref'),str))
            for key in ('evidence','limitations'):
                if row.get(key)==[]:row.pop(key)
            if field=='candidates' and row.get('open_question')=='':row.pop('open_question')
        # Only question snapshots imply a clues collection when expanded.
        if field in ('candidates','clues') and result.get(field)==[] and (field=='candidates' or 'question' in result):
            result.pop(field)
    if result.get('diagnostics')==[] and 'question' in result:result.pop('diagnostics')
    references=[item['ref'] for item in evidence]
    if references and all(path.startswith('inputs/history/') for path in references):
        base=posixpath.commonpath([posixpath.dirname(path) for path in references])+'/'
        if base.startswith('inputs/history/'):
            result['evidence_base']=base
            for item in evidence:item['ref']=item['ref'][len(base):]
    return result


def expand(memory):
    """Restore complete host facts while preserving frozen legacy snapshots."""
    if not isinstance(memory,dict):return memory
    result=copy.deepcopy(memory)
    if result.get('format')!='compact-v1':return result
    result.pop('format')
    base=result.pop('evidence_base',None)
    if base is not None and (not isinstance(base,str) or not base.startswith('inputs/history/')
            or not base.endswith('/') or any(part in ('.','..','') for part in base[:-1].split('/'))):
        raise ValueError('Exact memory evidence base required')
    result.setdefault('candidates',[])
    if 'question' in result:
        result.setdefault('clues',[]);result.setdefault('diagnostics',[])
    fields=('candidates','clues')+(() if 'retained_negatives' not in result else ('retained_negatives',))
    for field in fields:
        for row in rows(result,field):
            if 'pointer' in row:
                if 'source' in row or not isinstance(result.get('source'),dict):
                    raise ValueError('Exact memory row source required')
                row['source']=dict(copy.deepcopy(result['source']),pointer=row.pop('pointer'))
            row.setdefault('evidence',[])
            if field=='candidates':
                row.setdefault('limitations',[]);row.setdefault('open_question','')
            if base is not None:
                # The encoder strips this base from every ref, even when an
                # artifact's remaining name starts with inputs/ or inputs/history/.
                for item in row['evidence']:
                    ref=item.get('ref')
                    if isinstance(ref,str):
                        if ref.startswith('/') or any(part in ('.','..','') for part in ref.split('/')):
                            raise ValueError('Exact relative memory evidence required')
                        item['ref']=base+ref
    return result


def reference(value):
    """Validate a direct accepted content-page pointer without acquiring files."""
    if (not isinstance(value,dict) or set(value)!={'path','pointer'}
            or not isinstance(value['path'],str)
            or re.fullmatch(r'inputs/history/nodes/(?:[A-Za-z0-9._-]+/)?[0-9]{3,}/(?:research|index)\.json',value['path']) is None
            or value['pointer']!=('/research/candidate_memory' if value['path'].endswith('/index.json') else '/candidate_memory')):
        raise ValueError('Exact direct accepted memory reference required')
    return value


def resolve(research, *, load, current_ref=None):
    """Resolve at most one direct reference using the acquisition owner's loader."""
    result=expand_navigation(research)
    if 'candidate_memory_ref' in result:
        if 'candidate_memory' in result:raise ValueError('Memory snapshot and reference are ambiguous')
        ref=reference(result['candidate_memory_ref'])
        page=load(ref)
        content=page.get('research') if ref['pointer'].startswith('/research/') else page
        if (not isinstance(content,dict) or 'candidate_memory_ref' in content
                or not isinstance(content.get('candidate_memory'),dict)):
            raise ValueError('Memory reference must point directly to its accepted snapshot')
        result['candidate_memory']=expand(content['candidate_memory'])
    elif isinstance(result.get('candidate_memory'),dict):
        result['candidate_memory']=expand(result['candidate_memory'])
        if current_ref is not None:result['candidate_memory_ref']=copy.deepcopy(reference(current_ref))
    return result


def experiment_question(value):
    """A discovery, diagnostic or comparison question needs no hypothesis pair."""
    if (not isinstance(value, dict) or set(value) != {'question', 'change_criterion'}
            or any(not isinstance(value[key], str) or not value[key].strip() for key in value)):
        raise ValueError('experiment_question requires nonblank question and change_criterion')
    return copy.deepcopy(value)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _identity(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def rows(value, field):
    """Select only an explicitly authored collection; malformed input is inert."""
    selected=value.get(field) if isinstance(value,dict) else None
    return selected if isinstance(selected,list) else []


def _evidence(value, references, pointer, *, required=False):
    """Locate missing refs in the authored row without echoing unbound paths."""
    if not isinstance(value,list) or required and not value:
        return [],[dict(pointer=pointer,reason='invalid_evidence_memory_shape')]
    result=[];diagnostics=[]
    for index,item in enumerate(value):
        if (not isinstance(item,dict) or set(item)!={'ref','relation','note'}
                or not isinstance(item['ref'],str)
                or item['relation'] not in ('supports','opposes','unknown') or not _text(item['note'])):
            diagnostics.append(dict(pointer=pointer,reason='invalid_evidence_memory_shape'))
            break
        if item['ref'] not in references:
            diagnostics.append(dict(pointer=f'{pointer}/evidence/{index}/ref',reason='evidence_original_unavailable'))
        elif not diagnostics:
            result.append(dict(copy.deepcopy(item),ref=copy.deepcopy(references[item['ref']])))
    return ([] if diagnostics else result),diagnostics


def _negative_reference(value):
    return (isinstance(value,dict) and set(value)=={'original','pointer'}
        and _text(value['original']) and isinstance(value['pointer'],str)
        and re.fullmatch(r'/research_memory/clues/[0-9]+',value['pointer']) is not None)


def project(value, *, candidates, references, source):
    """Validate selected entries against already-produced exact public facts.

    ``candidates`` maps authored exact choices to canonical public choices;
    ``references`` maps readable exact paths to their immutable public locators.
    Scientific notes and limits remain authored claims, including negatives.
    A valid value is a complete snapshot; absent collections are empty.
    Invalid optional entries stay in the original and get a navigation diagnostic.
    """
    if (not isinstance(value,dict) or set(value)-{'question','candidates','clues','next_step'}
            or 'question' not in value or not isinstance(value['question'],str)
            or any(not isinstance(value[key],list) for key in ('candidates','clues') if key in value)):
        return dict(source=copy.deepcopy(source), candidates=[], diagnostics=[dict(pointer='/research_memory', reason='invalid_memory_shape')])
    result=dict(source=copy.deepcopy(source), question=value['question'], candidates=[], clues=[], diagnostics=[])
    if 'next_step' in value:
        if _next_step(value['next_step']):result['next_step']=copy.deepcopy(value['next_step'])
        else:result['diagnostics'].append(dict(pointer='/research_memory/next_step',reason='invalid_next_step_shape'))
    seen=set()
    for index, row in enumerate(rows(value,'candidates')):
        pointer=f'/research_memory/candidates/{index}'
        reason=None
        keys={'candidate','data','evaluation','evidence','failure_condition','open_question','limitations'}
        if (not isinstance(row, dict) or set(row) != keys
                or any(not _text(row.get(key)) for key in ('data','evaluation','failure_condition'))
                or not isinstance(row.get('open_question'), str)
                or not isinstance(row.get('limitations'), list)
                or any(not isinstance(text, str) for text in row['limitations'])
                or not isinstance(row.get('evidence'), list)):
            reason='invalid_candidate_memory_shape'
        if reason is None:
            try:choice=candidates.get(_identity(row['candidate']))
            except (TypeError,ValueError,UnicodeError):choice=None
            if choice is None:reason='candidate_original_unavailable'
        if reason is not None:
            result['diagnostics'].append(dict(pointer=pointer,reason=reason));continue
        evidence,diagnostics=_evidence(row['evidence'],references,pointer)
        if diagnostics:
            result['diagnostics'].extend(diagnostics);continue
        identity=_identity(choice)
        if identity in seen:
            result['diagnostics'].append(dict(pointer=pointer,reason='duplicate_exact_candidate'));continue
        seen.add(identity)
        result['candidates'].append(dict(copy.deepcopy(row),candidate=copy.deepcopy(choice),evidence=evidence,
            source=dict(copy.deepcopy(source),pointer=pointer)))
    if 'clues' in value:
        statements={'observed_fact','applicability','limited_negative','open_question'}
        for index,row in enumerate(value['clues']):
            pointer=f'/research_memory/clues/{index}'
            reason=None
            if (not isinstance(row,dict) or set(row)-statements-{'evidence','supersedes'}
                    or not any(_text(row.get(key)) for key in statements-{'applicability'})
                    or any(not _text(row[key]) for key in statements if key in row)
                    or 'limited_negative' in row and not _text(row.get('applicability'))):
                reason='invalid_clue_memory_shape'
            if reason is None and 'supersedes' in row and not _negative_reference(row['supersedes']):
                reason='invalid_negative_correction_shape'
            if reason is not None:
                result['diagnostics'].append(dict(pointer=pointer,reason=reason));continue
            evidence,diagnostics=_evidence(row.get('evidence'),references,pointer,required=True)
            if diagnostics:
                result['diagnostics'].extend(diagnostics);continue
            result['clues'].append(dict(copy.deepcopy(row),evidence=evidence,
                source=dict(copy.deepcopy(source),pointer=pointer)))
    return result


def _next_step(value):
    return isinstance(value,dict) and set(value)=={'action','reason'} and all(_text(item) for item in value.values())


def preview(science, *, memory, source, accepted=True):
    """Package authored claims and already-bound memory without reading originals.

    A summary or full understanding travels with every limitation. Candidate and
    clue rows remain indivisible, including conditional negatives and provenance.
    A stopped, unsealed output supplies its authored memory as written; that
    caller labels it once as unverified instead of binding its references.
    """
    from .contracts import result_summary
    science=science or {}
    if not accepted:
        # An unsealed author cannot supply host provenance, history, compact
        # encodings or omission counts. Keep only their authored snapshot slots.
        memory={key:copy.deepcopy(memory[key]) for key in ('question','candidates','clues','next_step')
            if isinstance(memory,dict) and key in memory}
    else:memory=expand(memory) or {}
    summary=result_summary(science)
    if 'summary' not in science and not summary:summary=None
    update_notice=''
    if memory.get('update_diagnostics'):
        update_notice='Memory update rejected. '+(
            'Retained memory: memory_source. ' if memory.get('source') is not None
            else 'No usable prior memory is available. ')+(
            'Submitted snapshot: update_source at /research_memory. See update_diagnostics. ')
    projection={}
    if memory.get('diagnostics'):
        projection=dict(diagnostics=copy.deepcopy(rows(memory,'diagnostics')),omitted_diagnostics=0)
        update_notice+=('Memory projection is partial. Invalid entries remain in memory_source at /research_memory. '
            'See diagnostics. ')
    if 'retained_negatives' in memory or 'omitted_retained_negatives' in memory:
        projection['retained_negatives']=copy.deepcopy(rows(memory,'retained_negatives'))
        projection['omitted_retained_negatives']=_negative_omissions(memory)
        if any(isinstance(row,dict) and 'superseded_by' in row for row in projection['retained_negatives']):
            update_notice+='Retained negatives marked superseded_by are historical claims corrected by the linked clue, not active negatives. '
    return dict(source=copy.deepcopy(source),memory_source=copy.deepcopy(memory.get('source')),
        update_source=copy.deepcopy(memory.get('update_source')),
        update_diagnostics=copy.deepcopy(rows(memory,'update_diagnostics')),omitted_update_diagnostics=0,
        scientific_summary=summary,current_understanding=science.get('scientific_result'),
        limitations=copy.deepcopy(science.get('limitations',[])),
        question=memory.get('question') if isinstance(memory.get('question'),str) else None,
        next_step=copy.deepcopy(memory.get('next_step')) if _next_step(memory.get('next_step')) else None,
        candidates=copy.deepcopy(rows(memory,'candidates')),clues=copy.deepcopy(rows(memory,'clues')),
        omitted_summary=0,omitted_understanding=0,omitted_limitations=0,
        omitted_question=0,omitted_next_step=0,omitted_candidates=0,
        omitted_clues=memory.get('omitted_clues',0) if type(memory.get('omitted_clues',0)) is int and memory.get('omitted_clues',0)>=0 else 0,
        **{key:copy.deepcopy(memory[key]) for key in ('question_source','next_step_source') if key in memory},
        **projection,interpretation=update_notice+
            'Authored claims and advisory next step; omissions remain unknown. Sources retain scope and limitations. No execution permission or scientific qualification.')


def preview_rows(value):
    """Expose only complete semantic units for either public handoff caller."""
    # One complete diagnostic locates a rejection or partial projection before science.
    result=([('update_diagnostic',row) for row in value.get('update_diagnostics',[])[:1]]
        or [('diagnostic',row) for row in value.get('diagnostics',[])[:1]])
    for field,kind in (('question','question'),('scientific_summary','summary'),('next_step','next_step')):
        if value.get(field) is not None:result.append((kind,value[field]))
    result.extend(('clue',row) for row in value['clues'])
    result.extend(('candidate',row) for row in value['candidates'])
    result.extend(('retained_negative',row) for row in value.get('retained_negatives',[]))
    if value.get('current_understanding') is not None:result.append(('understanding',value['current_understanding']))
    return result


def with_preview_rows(value, selected):
    """Retain whole claims and count every omitted authored unit."""
    kinds={kind for kind,_ in selected}
    result=copy.deepcopy({key:item for key,item in value.items()
        if key not in {'candidates','clues','retained_negatives','limitations','update_diagnostics','diagnostics'}})
    for field,kind,omitted in (('scientific_summary','summary','omitted_summary'),
            ('current_understanding','understanding','omitted_understanding'),
            ('question','question','omitted_question'),('next_step','next_step','omitted_next_step')):
        if kind not in kinds and value.get(field) is not None:
            result[field]=None;result[omitted]+=1
    if kinds & {'summary','understanding'}:
        result['limitations']=copy.deepcopy(value['limitations'])
    else:
        result['limitations']=[];result['omitted_limitations']+=len(value['limitations'])
    for field,kind in (('candidates','candidate'),('clues','clue')):
        result[field]=[copy.deepcopy(row) for selected_kind,row in selected if selected_kind==kind]
        result['omitted_'+field]+=len(value[field])-len(result[field])
    if 'retained_negatives' in value:
        result['retained_negatives']=[copy.deepcopy(row) for selected_kind,row in selected if selected_kind=='retained_negative']
        omitted=_negative_omissions(value)
        result['omitted_retained_negatives']=(omitted+len(value['retained_negatives'])-len(result['retained_negatives'])
            if omitted is not None else None)
    for field,kind in (('update_diagnostics','update_diagnostic'),('diagnostics','diagnostic')):
        if field in value:
            result[field]=[copy.deepcopy(row) for selected_kind,row in selected if selected_kind==kind]
            result['omitted_'+field]=value.get('omitted_'+field,0)+len(value[field])-len(result[field])
    return result


def fit_preview(value, *, max_bytes, build=lambda value:value):
    """Fit exact written UTF-8 bytes, including the caller's complete envelope."""
    from . import execution_facts
    candidates=preview_rows(value)
    priority=list(range(len(candidates)))
    retained=[index for index,(kind,_) in enumerate(candidates) if kind=='retained_negative']
    order=_negative_priority([candidates[index][1] for index in retained])
    for position,index in zip(retained,order):priority[position]=retained[index]
    return execution_facts.fit_rows(candidates,priority=priority,
        build=lambda selected:build(with_preview_rows(value,selected)),max_bytes=max_bytes)


def _negative_priority(negatives):
    """Select active claims before history, newest first within each group."""
    return sorted(range(len(negatives)),key=lambda index:('superseded_by' in negatives[index],-index))


def _negative_identity(row):
    return (row.get('limited_negative'), row.get('applicability'), _identity(row.get('evidence', [])))


def _negative_omissions(memory):
    value=memory.get('omitted_retained_negatives',0)
    return value if type(value) is int and value>=0 else None


def _negative_target(row):
    source=row.get('source')
    if not isinstance(source,dict):return None
    target={key:source.get(key) for key in ('original','pointer')}
    return _identity(target) if _negative_reference(target) else None


def _prior_negatives(previous):
    return [row for field in ('retained_negatives','clues') for row in rows(previous,field)
        if isinstance(row,dict) and _text(row.get('limited_negative'))
        and _text(row.get('applicability')) and row.get('evidence')]


def _correction_identity(row):
    return _identity({key:value for key,value in row.items() if key!='source'})


def _bind_corrections(previous, result):
    """Only an authored evidence-bearing clue can close one exact prior claim."""
    negatives=_prior_negatives(previous)
    targets={_negative_target(row) for row in negatives if 'superseded_by' not in row}
    closed={_negative_target(row) for row in negatives if 'superseded_by' in row}
    # A complete snapshot may repeat its immediate predecessor's correction.
    # Comparing the whole authored unit preserves evidence and conditional scope.
    repeated={_correction_identity(row) for row in rows(previous,'clues') if 'supersedes' in row}
    seen=set()
    selected=[]
    for row in rows(result,'clues'):
        if 'supersedes' not in row:
            selected.append(row);continue
        target=_identity(row['supersedes'])
        reason=('duplicate_negative_correction' if target in seen else
            None if target in targets or target in closed and _correction_identity(row) in repeated else
            'conflicting_negative_correction' if target in closed else 'negative_original_unavailable')
        if reason:
            result['diagnostics'].append(dict(pointer=row['source']['pointer'],reason=reason))
        else:selected.append(row)
        seen.add(target)
    if 'clues' in result:result['clues']=selected


def _carry_negatives(previous, current_clues, *, corrections=None):
    """Preserve earlier bound limited_negative clues omitted by a newer snapshot."""
    if not isinstance(previous, dict):
        return [], 0
    covered = {_negative_identity(row) for row in current_clues if _text(row.get('limited_negative'))}
    if corrections is None:
        corrections={_identity(row['supersedes']):row['source'] for row in current_clues if 'supersedes' in row}
    carried = []
    histories=set()
    for row in _prior_negatives(previous):
        identity = _negative_identity(row)
        target=_negative_target(row)
        replacement=corrections.get(target)
        historical='superseded_by' in row or replacement is not None
        if historical:
            if target in histories:continue
            histories.add(target)
        elif identity in covered:
            continue
        if not historical:covered.add(identity)
        retained=copy.deepcopy(row)
        if replacement is not None and 'superseded_by' not in retained:
            retained['superseded_by']=copy.deepcopy(replacement)
        carried.append(retained)
    overflow = max(0, len(carried) - MAX_RETAINED_NEGATIVES)
    prior_omitted=_negative_omissions(previous)
    omitted = prior_omitted + overflow if prior_omitted is not None else None
    selected=set(_negative_priority(carried)[:MAX_RETAINED_NEGATIVES])
    return [row for index,row in enumerate(carried) if index in selected], omitted


def _merge_memo_delta(previous, result):
    """Carry already-bound rows without assigning them the new memo's origin.

    CLI memos add claims; an explicitly authored JSON snapshot still replaces
    them. Keep one copy of each complete authored unit rather than nesting old
    snapshots. Limited negatives use the existing bounded carry path below.
    """
    previous=previous or {}
    result['candidates']=copy.deepcopy(rows(previous,'candidates'))
    non_negatives=[];negatives=[];seen=set()
    for row in [*(row for row in rows(previous,'clues') if not _text(row.get('limited_negative'))),
                *rows(result,'clues')]:
        identity=_correction_identity(row)
        if identity in seen:continue
        seen.add(identity)
        if _text(row.get('limited_negative')):
            negatives.append(copy.deepcopy(row))
        else:
            non_negatives.append(copy.deepcopy(row))
    prior_omitted=previous.get('omitted_clues',0)
    prior_omitted=prior_omitted if type(prior_omitted) is int and prior_omitted>=0 else 0
    overflow=max(0,len(non_negatives)+len(negatives)-MAX_MERGED_CLUES)
    negatives=negatives[-MAX_MERGED_CLUES:]
    remaining=MAX_MERGED_CLUES-len(negatives)
    non_negatives=non_negatives[-remaining:] if remaining else []
    total_omitted=prior_omitted+overflow
    if total_omitted:
        result['omitted_clues']=total_omitted
    result['clues']=non_negatives+negatives
    for field,selected in (('question',_text),('next_step',_next_step)):
        if selected(result.get(field)):
            result[field+'_source']=dict(copy.deepcopy(result['source']),pointer='/research_memory/'+field)
        elif selected(previous.get(field)):
            result[field]=copy.deepcopy(previous[field])
            origin=previous.get(field+'_source')
            if origin is None and isinstance(previous.get('source'),dict):
                origin=dict(copy.deepcopy(previous['source']),pointer='/research_memory/'+field)
            if origin is not None:result[field+'_source']=copy.deepcopy(origin)


def retain(prior, job, payload, *, source, facts, memo_delta=False):
    """Carry W's selected memory through consultations and new contexts."""
    previous=expand(prior.get('candidate_memory'))
    if job['role'] != 'W' or payload.get('research_memory') is None:
        return previous
    if facts is None:
        result=previous if previous is not None else dict(source=None,candidates=[])
        result['update_diagnostics']=[dict(pointer='/research_memory',reason='accepted_memory_facts_unavailable')]
        result['update_source']=copy.deepcopy(source)
        return result
    result=project(payload['research_memory'],candidates=facts['candidates'],references=facts['references'],source=source)
    _bind_corrections(previous,result)
    # Incremental memos keep each independently projected clue, including when
    # a sibling is invalid. Complete authored snapshots keep their fallback
    # semantics so an invalid replacement cannot discard usable clue context.
    # An unavailable candidate stays row-local when complete new clues were
    # independently projected; any other diagnostic keeps the fallback below.
    candidate_lookup_only=bool(result.get('clues')) and all(
        row['reason']=='candidate_original_unavailable' for row in result['diagnostics'])
    clues_selected='clues' in payload['research_memory'] if isinstance(payload['research_memory'],dict) else False
    if not memo_delta and result['diagnostics'] and not candidate_lookup_only and (not (result['candidates'] or result.get('clues'))
            or clues_selected or previous is not None and previous.get('clues')):
        # A failed or unprojected empty state with no authored navigation cannot
        # supply fallback content when this projection has complete rows. Clean
        # empty snapshots and any prior question, next step or row retain their
        # snapshot semantics.
        if previous is not None and not (
                (result['candidates'] or result.get('clues'))
                and (previous.get('diagnostics') or previous.get('source') is None)
                and not (previous.get('candidates') or previous.get('clues') or previous.get('retained_negatives'))
                and not _text(previous.get('question')) and not _next_step(previous.get('next_step'))):
            previous['update_diagnostics']=result['diagnostics']
            previous['update_source']=copy.deepcopy(source)
            return previous
    intentional_clear=(not memo_delta and not result['diagnostics'] and not result['candidates'] and not result['clues']
        and not _text(result.get('question')) and not _next_step(result.get('next_step')))
    current_corrections={_identity(row['supersedes']):row['source'] for row in rows(result,'clues') if 'supersedes' in row}
    if memo_delta:
        _merge_memo_delta(previous,result)
    if not intentional_clear:
        carried, omitted = _carry_negatives(previous, rows(result, 'clues'), corrections=current_corrections)
        if carried or omitted != 0:
            result['retained_negatives'] = carried
            if omitted != 0:
                result['omitted_retained_negatives'] = omitted
    result['scope']='W-selected scientific claims and exact originals; applicability and limited negatives remain authored claims, never global rejection, ranking, execution permission or qualification.'
    return result
