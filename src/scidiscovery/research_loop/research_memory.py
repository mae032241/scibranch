"""Pure projections of W-selected scientific memory and experiment purposes.

The existing publisher supplies accepted identities and writes the navigation.
This module never loads evidence, chooses candidates, or grants permissions.
"""
from __future__ import annotations

import copy
import json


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


def _evidence(value, references, *, required=False):
    if not isinstance(value,list) or required and not value:
        return [],'invalid_evidence_memory_shape'
    result=[]
    for item in value:
        if (not isinstance(item,dict) or set(item)!={'ref','relation','note'}
                or not isinstance(item['ref'],str)
                or item['relation'] not in ('supports','opposes','unknown') or not _text(item['note'])):
            return [],'invalid_evidence_memory_shape'
        if item['ref'] not in references:
            return [],'evidence_original_unavailable'
        result.append(dict(copy.deepcopy(item),ref=copy.deepcopy(references[item['ref']])))
    return result,None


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
        if reason is None:
            evidence,reason=_evidence(row['evidence'],references)
        if reason is not None:
            result['diagnostics'].append(dict(pointer=pointer,reason=reason));continue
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
            if (not isinstance(row,dict) or set(row)-statements-{'evidence'}
                    or not any(_text(row.get(key)) for key in statements-{'applicability'})
                    or any(not _text(row[key]) for key in statements if key in row)
                    or 'limited_negative' in row and not _text(row.get('applicability'))):
                reason='invalid_clue_memory_shape'
            if reason is None:
                evidence,reason=_evidence(row.get('evidence'),references,required=True)
            if reason is not None:
                result['diagnostics'].append(dict(pointer=pointer,reason=reason));continue
            result['clues'].append(dict(copy.deepcopy(row),evidence=evidence,
                source=dict(copy.deepcopy(source),pointer=pointer)))
    return result


def _next_step(value):
    return isinstance(value,dict) and set(value)=={'action','reason'} and all(_text(item) for item in value.values())


def preview(science, *, memory, source):
    """Package authored claims and already-bound memory without reading originals.

    A summary or full understanding travels with every limitation. Candidate and
    clue rows remain indivisible, including conditional negatives and provenance.
    A stopped, unsealed output supplies its authored memory as written; that
    caller labels it once as unverified instead of binding its references.
    """
    from .contracts import result_summary
    science=science or {};memory=memory or {}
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
    return dict(source=copy.deepcopy(source),memory_source=copy.deepcopy(memory.get('source')),
        update_source=copy.deepcopy(memory.get('update_source')),
        update_diagnostics=copy.deepcopy(rows(memory,'update_diagnostics')),omitted_update_diagnostics=0,
        scientific_summary=summary,current_understanding=science.get('scientific_result'),
        limitations=copy.deepcopy(science.get('limitations',[])),
        question=memory.get('question') if isinstance(memory.get('question'),str) else None,
        next_step=copy.deepcopy(memory.get('next_step')) if _next_step(memory.get('next_step')) else None,
        candidates=copy.deepcopy(rows(memory,'candidates')),clues=copy.deepcopy(rows(memory,'clues')),
        omitted_summary=0,omitted_understanding=0,omitted_limitations=0,
        omitted_question=0,omitted_next_step=0,omitted_candidates=0,omitted_clues=0,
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
    if value.get('current_understanding') is not None:result.append(('understanding',value['current_understanding']))
    return result


def with_preview_rows(value, selected):
    """Retain whole claims and count every omitted authored unit."""
    kinds={kind for kind,_ in selected}
    result=copy.deepcopy({key:item for key,item in value.items()
        if key not in {'candidates','clues','limitations','update_diagnostics','diagnostics'}})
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
    for field,kind in (('update_diagnostics','update_diagnostic'),('diagnostics','diagnostic')):
        if field in value:
            result[field]=[copy.deepcopy(row) for selected_kind,row in selected if selected_kind==kind]
            result['omitted_'+field]=value.get('omitted_'+field,0)+len(value[field])-len(result[field])
    return result


def fit_preview(value, *, max_bytes, build=lambda value:value):
    """Fit exact written UTF-8 bytes, including the caller's complete envelope."""
    from . import execution_facts
    candidates=preview_rows(value)
    return execution_facts.fit_rows(candidates,priority=range(len(candidates)),
        build=lambda selected:build(with_preview_rows(value,selected)),max_bytes=max_bytes)


def retain(prior, job, payload, *, source, facts):
    """Carry W's selected memory through consultations and new contexts."""
    previous=copy.deepcopy(prior.get('candidate_memory'))
    if job.get('research_strategy_version') != 3 or job['role'] != 'W' or payload.get('research_memory') is None:
        return previous
    if facts is None:
        result=previous if previous is not None else dict(source=None,candidates=[])
        result['update_diagnostics']=[dict(pointer='/research_memory',reason='accepted_memory_facts_unavailable')]
        result['update_source']=copy.deepcopy(source)
        return result
    result=project(payload['research_memory'],candidates=facts['candidates'],references=facts['references'],source=source)
    # Preserve legacy partial candidate updates. Once clues participate, an
    # invalid optional update must not silently discard usable clue context.
    # An unavailable candidate stays row-local when complete new clues were
    # independently projected; any other diagnostic keeps the fallback below.
    candidate_lookup_only=bool(result.get('clues')) and all(
        row['reason']=='candidate_original_unavailable' for row in result['diagnostics'])
    clues_selected='clues' in payload['research_memory'] if isinstance(payload['research_memory'],dict) else False
    if result['diagnostics'] and not candidate_lookup_only and (not (result['candidates'] or result.get('clues'))
            or clues_selected or previous is not None and previous.get('clues')):
        # A failed or unprojected empty state with no authored navigation cannot
        # supply fallback content when this projection has complete rows. Clean
        # empty snapshots and any prior question, next step or row retain their
        # snapshot semantics.
        if previous is not None and not (
                (result['candidates'] or result.get('clues'))
                and (previous.get('diagnostics') or previous.get('source') is None)
                and not (previous.get('candidates') or previous.get('clues'))
                and not _text(previous.get('question')) and not _next_step(previous.get('next_step'))):
            previous['update_diagnostics']=result['diagnostics']
            previous['update_source']=copy.deepcopy(source)
            return previous
    result['scope']='W-selected scientific claims and exact originals; applicability and limited negatives remain authored claims, never global rejection, ranking, execution permission or qualification.'
    return result
