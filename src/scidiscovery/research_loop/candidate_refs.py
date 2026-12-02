"""Scientific candidate references bound privately to unchanged canonical IDs.

Only declared candidate identity slots in framework-produced views are projected.
Scientific prose, metric names, source files and arbitrary user JSON are untouched.
"""
import copy
import re

_MACHINE_CANDIDATE=re.compile(r'local-[0-9]+-[A-Za-z0-9._-]+-[0-9]+\Z')
_REFERENCE=re.compile(r'[HWAE]\d{3,}-C\d{3,}(?:/artifacts/.+)?\Z')
_SHORT_CALL_REF=re.compile(r'(?:[HWAE]\d{3,}-)?C(\d{1,6})\Z')
_ORIGIN_CANDIDATE=re.compile(r'source:([^:]+):(.+)\Z', re.DOTALL)
_SLOTS={'id','candidate_id','candidate_ids','parent_candidate','original_candidate',
    'recommendation','candidate_recommendation','subject'}


class UnresolvedCandidateReference(ValueError):
    """An authored choice needs a more specific listed candidate reference."""


def valid_parent_id(value):
    """Bound typed host keys separately; callers still bind the exact producer."""
    if not isinstance(value,str):return False
    if 0<len(value.encode())<=80:return True
    match=_ORIGIN_CANDIDATE.fullmatch(value)
    return match is not None and 0<len(match[2].encode())<=80


def origin_candidate(identity, raw_id):
    """A private control key; the retained scientific identifier stays intact."""
    if not isinstance(raw_id, str) or _MACHINE_CANDIDATE.fullmatch(raw_id):
        return raw_id
    if _ORIGIN_CANDIDATE.fullmatch(raw_id):
        return raw_id  # Only framework input views use this reserved ':' form.
    from . import originals
    return 'source:' + originals.identity_key(identity) + ':' + raw_id


def original_id(identity, candidate):
    from . import originals
    match = _ORIGIN_CANDIDATE.fullmatch(candidate) if isinstance(candidate, str) else None
    return match[2] if match is not None and match[1] == originals.identity_key(identity) else candidate


def in_instance(root, step, raw_id):
    from . import originals
    return origin_candidate(originals.node(root, step).origin_identity, raw_id) if originals.inherited(root, step) else raw_id


def source_input_ids(value, payload):
    """Select only typed references in the already loaded scientific facts."""
    identities = set()
    for field in ('current_candidate', 'actual_submission'):
        identity = (value.get(field) or {}).get('candidate_id')
        if isinstance(identity, str):identities.add(identity)
    for context in value.get('contexts', []):
        identity = context.get('candidate_id')
        if isinstance(identity, str):identities.add(identity)
        parent = context.get('parent') or {}
        identity = parent.get('candidate_id')
        if parent.get('source') != 'same_node_completed_call' and isinstance(identity, str):
            identities.add(identity)
    identity = payload.get('candidate_recommendation')
    if isinstance(identity, str):identities.add(identity)
    selected = payload.get('implementation_selection')
    if isinstance(selected, list):
        identities.update(identity for identity in selected if isinstance(identity, str))
    comparison = payload.get('candidate_comparison')
    if isinstance(comparison, dict) and isinstance(comparison.get('rows'), list):
        for row in comparison['rows']:
            identity = row.get('candidate_id') if isinstance(row, dict) else None
            if isinstance(identity, str):identities.add(identity)
    nominations=payload.get('candidate_nominations')
    if isinstance(nominations,dict):
        for kind in ('representatives','extras'):
            for row in nominations.get(kind,[]) if isinstance(nominations.get(kind),list) else []:
                identity=row.get('candidate') if isinstance(row,dict) else None
                if isinstance(identity,str):identities.add(identity)
    return identities - {row['id'] for row in value.get('candidates', [])}


def source_input_mapping_from_rows(source, job, rows):
    """Bind addressed inputs from produced accepted rows, without loading history."""
    prefix = job.get('history',{}).get('prefix')
    result = {}
    for raw, row in rows.items():
        canonical = origin_candidate(source.origin_identity, raw)
        if _MACHINE_CANDIDATE.fullmatch(raw) or _ORIGIN_CANDIDATE.fullmatch(raw):
            result[raw] = raw
            continue
        if row is None:
            result[raw] = raw
            continue
        if prefix is None and raw not in job.get('history',{}).get('candidate_ids',[]):
            result[raw] = raw
            continue
        if (row.get('origin_identity') != source.origin_identity
                or row.get('observation', {}).get('id') != canonical
                or type(row.get('first_step')) is not int or row['first_step'] <= 0):
            raise ValueError('Candidate input differs from its exact frozen original')
        if (row['first_step'] >= job['step'] or prefix is not None
                and (prefix['count'] == 0 or row['first_step'] > prefix['cutoff'])):
            if prefix is None:
                raise ValueError('Candidate input differs from its exact frozen original')
            # A consuming head can know a candidate first observed after this
            # author spoke. Its later registration cannot resolve old advice.
            result[raw] = raw
            continue
        result[raw] = canonical
    return result


def source_input_mapping(source, job, *, _active=None):
    """Resolve input IDs by exact observed producers, never equal raw labels."""
    from . import originals, contracts as c
    active = set() if _active is None else _active
    key = (originals.identity_key(source.origin_identity), source.step)
    if key in active or len(active) >= 16:
        raise ValueError('Candidate source input ancestry is cyclic or exceeds its bound')
    if job.get('fork_source') is not None:
        original = originals.source_for_ref(source, job['fork_source']['job'])
        originals.resolve_ref(original, job['fork_source']['job'])
        return source_input_mapping(original, originals.source_job(original), _active={*active, key})
    known = job.get('history', {}).get('candidate_ids', [])
    result = {item: item for item in known if _MACHINE_CANDIDATE.fullmatch(item) or _ORIGIN_CANDIDATE.fullmatch(item)}
    owners = {}
    for row in job.get('history', {}).get('nodes', []):
        producer = originals.dependency(source, row['step'], seal_ref=row['seal_ref'])
        seal = c.read(originals.source_record(producer, 'result-identity.json'))
        receipt = seal.get('observations')
        if receipt is None:
            continue
        observation = c.read(originals.resolve_ref(producer, receipt))
        for item in observation['candidates']:
            raw = item['id']
            if raw in known and raw not in result:
                owners.setdefault(raw, []).append(producer.origin_identity)
    for raw, identities in owners.items():
        own = [identity for identity in identities if identity == source.origin_identity]
        identities = own or identities
        keys = {origin_candidate(identity, raw) for identity in identities}
        if len(keys) != 1:
            raise ValueError('Candidate input has ambiguous original instance identity')
        result[raw] = keys.pop()
    return result


def source_observation(source, job, value, *, input_mapping=None, own_ids=None):
    """Project host observations, optionally limiting local IDs to a known collision."""
    inputs = source_input_mapping(source, job) if input_mapping is None else input_mapping
    own = {row['id']: origin_candidate(source.origin_identity, row['id'])
        for row in value['candidates'] if own_ids is None or row['id'] in own_ids}
    result = copy.deepcopy(value)
    def bind(proof):
        if own_ids is None and isinstance(proof, dict) and proof.get('retention') == 'archived':
            proof.setdefault('origin_identity', source.origin_identity)
    for row in result['candidates']:
        row['id'] = own.get(row['id'], row['id'])
        for proof in row.get('evidence', []):
            bind(proof)
    for field in ('current_candidate', 'actual_submission'):
        row = result.get(field)
        if row is not None and row.get('candidate_id') is not None:
            identity = row['candidate_id']
            row['candidate_id'] = own.get(identity, inputs.get(identity, identity))
            for proof in row.get('evidence', []):
                bind(proof)
            if row.get('artifact') is not None:
                bind(row['artifact'])
    for row in result.get('contexts', []):
        identity = row['candidate_id']
        row['candidate_id'] = own.get(identity, inputs.get(identity, identity))
        parent = row.get('parent')
        if parent is not None and parent.get('candidate_id') is not None:
            identity = parent['candidate_id']
            local_parent = origin_candidate(source.origin_identity, identity) if own_ids is None else identity
            parent['candidate_id'] = (own.get(identity, local_parent)
                if parent.get('source') == 'same_node_completed_call' else inputs.get(identity, identity))
        for proof in row.get('proofs', []):
            bind(proof)
        from . import lineage
        for artifact in lineage.context_artifacts(row):bind(artifact)
    for call in result.get('managed_calls', []):
        for field in ('accepted', 'completed', 'terminal', 'observation', 'retirement'):
            bind(call.get(field))
        for field in ('originals', 'outputs'):
            for proof in call.get(field, []):
                bind(proof)
        for reg in call.get('candidate_registrations', []):
            if isinstance(reg, dict):
                bind(reg.get('proof'))
    return result


def source_job_view(source, job, *, input_mapping=None):
    result = copy.deepcopy(job)
    mapping = source_input_mapping(source, job) if input_mapping is None else input_mapping
    history = result.get('history', {})
    history['candidate_ids'] = [mapping.get(item, item) for item in history.get('candidate_ids', [])]
    if 'candidate_references' in history:
        history['candidate_references'] = {mapping.get(key, key): value for key, value in history['candidate_references'].items()}
    return result


def _input_mapping(root, job, source=None):
    if job.get('fork_source') is None:
        return {}
    from . import originals
    if source is None:
        if root is None:
            return {}
        source = originals.selected_source(root)
    else:
        source = originals.source_for_ref(source, job['fork_source']['job'])
    return source_input_mapping(source, originals.source_job(source))


def available_ids(root, job, *, source=None):
    raise ValueError('Candidate membership requires an exact point identity')


def stopped_reference(job, identity):
    """Resolve only the explicitly frozen stopped call's candidate slots."""
    rows=(job.get('stopped_candidates') or {}).get('candidates',[])
    matches=[row for row in rows if identity in (row['candidate_id'],row['reference'])]
    if len(matches)>1:raise ValueError('Stopped candidate reference is ambiguous')
    return matches[0] if matches else None


def is_available(root,job,identity):
    if stopped_reference(job,identity) is not None:return True
    allow_short=True
    short=short_handle(identity)
    stopped_short=[]
    if short is not None:
        stopped_rows=(job.get('stopped_candidates') or {}).get('candidates',[])
        stopped_short=[row for row in stopped_rows if short in short_aliases(row['reference'])]
        if len(stopped_short)>1:return False
    from . import accepted_prefix
    try:retained=accepted_prefix.candidate(root,accepted_prefix.for_job(job),identity,allow_short=allow_short)
    except UnresolvedCandidateReference:return False
    except FileNotFoundError:retained=None
    except ValueError as error:
        if str(error)=='Candidate reference is outside this frozen scientific task':retained=None
        else:raise
    if stopped_short:
        if retained is not None and retained['observation']['id']!=stopped_short[0]['candidate_id']:
            return False
        return True
    return retained is not None


def references(records):
    """Assign from each immutable source call order, including unsuccessful calls."""
    result={};owners={}
    for record in records:
        observed=record.get('observation') or {}
        calls={row['call_id']:number for number,row in enumerate(observed.get('managed_calls',[]),1)}
        from . import generic_results
        canonical={generic_results.identity(row,item):(calls[row['call_id']],item['artifact'])
            for row in observed.get('managed_calls',[])
            for item in generic_results.declarations(row)
            if isinstance(item,dict) and isinstance(item.get('artifact'),str)}
        for candidate in observed.get('candidates',[]):
            identity=candidate['id']
            if _ORIGIN_CANDIDATE.fullmatch(identity):
                if identity not in result:
                    result[identity] = f'{record["role"]}{record["step"]:03d}-C{observed["candidates"].index(candidate)+1:03d}'
                continue
            if not _MACHINE_CANDIDATE.fullmatch(identity):continue
            if identity in result:continue  # Re-observation retains its original reference.
            if identity not in canonical:raise ValueError('Candidate reference lacks its exact original call')
            call_number,artifact=canonical[identity]
            ref=f'{record["role"]}{record["step"]:03d}-C{call_number:03d}/{artifact}'
            if identity in result and result[identity]!=ref or ref in owners and owners[ref]!=identity:
                raise ValueError('Candidate reference is ambiguous')
            result[identity]=ref;owners[ref]=identity
    return result


def for_job(job):
    return {**(job.get('history') or {}).get('candidate_references',{}),
        **(job.get('stopped_candidates') or {}).get('candidate_references',{})}


def public_reference(root, job, identity):
    stopped=stopped_reference(job,identity)
    if stopped is not None:return stopped['reference']
    if isinstance(identity,str) and root is not None and 'prefix' in job.get('history',{}):
        from . import accepted_prefix
        try:return accepted_prefix.candidate(root,accepted_prefix.for_job(job),identity).get('public_reference',identity)
        except FileNotFoundError:pass
        except ValueError:
            if _MACHINE_CANDIDATE.fullmatch(identity):raise
    mapping=for_job(job)
    if identity in mapping:return mapping[identity]
    if isinstance(identity,str) and _MACHINE_CANDIDATE.fullmatch(identity):
        raise ValueError('Candidate has no frozen scientific reference')
    return identity


def public_fields(value, mapping):
    """Project candidate slots in a typed framework view, never arbitrary science."""
    if isinstance(value,list):return [public_fields(item,mapping) for item in value]
    if not isinstance(value,dict):return value
    result={}
    for key,item in value.items():
        if key in {'original_source','job_ref','task_ref','raw_ref','result_ref','seal_ref','source_ref','source_h_ref','source_a_ref','execution_key','root_intent_ref','compiler_ref','client_binding','origin_identity'}:continue
        if key in _SLOTS and isinstance(item,str):result[key]=mapping.get(item,item)
        elif key=='candidate_ids' and isinstance(item,list):result[key]=[mapping.get(identity,identity) if isinstance(identity,str) else identity for identity in item]
        elif key in {'metrics','scientific_result','text','reported','result'}:result[key]=item
        else:result[key]=public_fields(item,mapping)
    return result


def public_science_fields(value, mapping):
    """Project only declared choice slots in an authored scientific response."""
    result=dict(value)
    chosen=result.get('candidate_recommendation')
    if isinstance(chosen,str):result['candidate_recommendation']=mapping.get(chosen,chosen)
    nominations=result.get('candidate_nominations')
    if isinstance(nominations,dict):
        nominations=copy.deepcopy(nominations)
        for field in ('representatives','extras'):
            for row in nominations.get(field,[]) if isinstance(nominations.get(field),list) else []:
                if isinstance(row,dict) and isinstance(row.get('candidate'),str):
                    row['candidate']=mapping.get(row['candidate'],row['candidate'])
        result['candidate_nominations']=nominations
    selected=result.get('implementation_selection')
    if isinstance(selected,list):
        result['implementation_selection']=[mapping.get(item,item) if isinstance(item,str) else item for item in selected]
    table=result.get('candidate_comparison')
    if isinstance(table,dict) and isinstance(table.get('rows'),list):
        rows=[]
        for row in table['rows']:
            if isinstance(row,dict) and isinstance(row.get('candidate_id'),str):
                row=dict(row,candidate_id=mapping.get(row['candidate_id'],row['candidate_id']))
            rows.append(row)
        result['candidate_comparison']=dict(table,rows=rows)
    return result


def short_handle(identity):
    if not isinstance(identity, str):return None
    match = _SHORT_CALL_REF.fullmatch(identity)
    if match is None:return None
    ordinal = int(match[1])
    return (identity.split('-', 1)[0] + '-' if '-' in identity else '') + f'C{ordinal:03d}'


def short_aliases(reference):
    match = re.fullmatch(r'([HWAE]\d{3,})-C(\d{3,})(?:/artifacts/.+)?', reference)
    if match is None:return []
    return [f'{match[1]}-C{int(match[2]):03d}', f'C{int(match[2]):03d}']


def _resolve_short_handle(identity, mapping):
    """Resolve an unambiguous short call handle (W001-C001 or C001) against listed references."""
    short = short_handle(identity)
    if short is None:return None
    hits = [canonical for canonical, ref in mapping.items() if short in short_aliases(ref)]
    if len(hits) > 1:
        raise UnresolvedCandidateReference('Candidate reference is ambiguous')
    return hits[0] if len(hits) == 1 else None


def resolve_reference(root, job, identity, *, source=None, source_facts=None, version=2, exact_only=False, resolution_evidence=None):
    if type(version) is not int or version not in (1,2):
        raise ValueError('Unsupported candidate reference version')
    if identity is not None and not isinstance(identity,str):
        raise ValueError('Candidate reference must name one exact scientific object')
    if identity is None:return None
    def retained_identity(*,allow_short=True):
        if source_facts is not None and 'candidate_rows' in source_facts:
            rows=source_facts['candidate_rows'].values()
            exact=[row for row in rows if identity in
                (row['observation']['id'],row.get('public_reference'))]
            short=short_handle(identity) if allow_short else None
            if (short is not None and (version==1 or not exact)
                    and source_facts.get('candidate_short_aliases',True) is False
                    and job.get('history',{}).get('prefix',{}).get('count',0)):
                raise UnresolvedCandidateReference('Short candidate reference is unavailable for this older prefix; use the full listed scientific reference')
            matches=[row for row in rows if short in short_aliases(row.get('public_reference',''))] if short else []
            hits=(matches or exact) if version==1 else (exact or matches)
            if len(hits)>1:raise UnresolvedCandidateReference('Candidate reference is ambiguous')
            if not hits:raise ValueError('Candidate reference is outside this frozen scientific task')
            row=hits[0]
            value=row['observation']['id']
            if resolution_evidence is not None:resolution_evidence.setdefault('candidate_rows',{})[value]=row
            return original_id(source.origin_identity,value) if source is not None and source.inherited else value
        from . import accepted_prefix
        row=accepted_prefix.candidate(root,accepted_prefix.for_job(job),identity,
            allow_short=allow_short,short_first=version==1)
        value=row['observation']['id']
        if resolution_evidence is not None:resolution_evidence.setdefault('candidate_rows',{})[value]=row
        return original_id(source.origin_identity,value) if source is not None and source.inherited else value
    if exact_only:
        if ((source_facts is not None and 'candidate_rows' in source_facts)
                or root is not None and 'prefix' in job.get('history',{})):
            return retained_identity(allow_short=False)
        mapping=for_job(job);hits=[canonical for canonical,reference in mapping.items() if reference==identity]
        if len(hits)>1:raise UnresolvedCandidateReference('Candidate reference is ambiguous')
        if hits:
            inputs=_input_mapping(root,job,source)
            return inputs.get(hits[0],hits[0])
        raise ValueError('Candidate reference is outside this frozen scientific task')
    stopped=stopped_reference(job,identity)
    if stopped is not None:
        if identity!=stopped['reference']:raise ValueError('Use the listed scientific candidate reference')
        return stopped['candidate_id']
    if short_handle(identity) is not None and root is not None and 'prefix' in job.get('history', {}):
        from . import accepted_prefix
        if version >= 2:
            try:
                return retained_identity(allow_short=False)
            except FileNotFoundError:
                pass
            except ValueError as error:
                if str(error)!='Candidate reference is outside this frozen scientific task':raise
            mapping = for_job(job)
            inverse = {ref: canonical for canonical, ref in mapping.items()}
            if len(inverse) == len(mapping) and identity in inverse:
                return inverse[identity]
        short = _resolve_short_handle(identity, for_job(job))
        try:
            retained=retained_identity()
        except FileNotFoundError:
            retained=None
        except ValueError as error:
            if str(error)!='Candidate reference is outside this frozen scientific task':raise
            retained=None
        if retained is not None:
            if short is not None and short!=retained:raise UnresolvedCandidateReference('Candidate reference is ambiguous')
            short=retained
        if short is not None:return short
        if _REFERENCE.fullmatch(identity):raise ValueError('Candidate reference is outside this frozen scientific task')
        return identity
    if root is not None and isinstance(identity,str) and 'prefix' in job.get('history',{}):
        from . import accepted_prefix
        try:return retained_identity()
        except FileNotFoundError:
            short = _resolve_short_handle(identity, for_job(job))
            if short is not None:
                return short
            if _REFERENCE.fullmatch(identity):raise ValueError('Candidate reference is outside this frozen scientific task')
            return identity
        except ValueError as error:
            if str(error)=='Candidate reference is outside this frozen scientific task':
                short = _resolve_short_handle(identity, for_job(job))
                if short is not None:
                    return short
                if _REFERENCE.fullmatch(identity):raise
                return identity
            raise
    mapping=for_job(job);inverse={ref:canonical for canonical,ref in mapping.items()}
    if len(inverse)!=len(mapping):raise ValueError('Candidate reference is ambiguous')
    inputs = _input_mapping(root, job, source)
    if identity in inverse:return inputs.get(inverse[identity], inverse[identity])
    short = _resolve_short_handle(identity, mapping)
    if short is not None:return inputs.get(short, short)
    if identity in inputs:return inputs[identity]
    if isinstance(identity,str) and _REFERENCE.fullmatch(identity):
        raise ValueError('Candidate reference is outside this frozen scientific task')
    if identity in mapping:raise ValueError('Use the listed scientific candidate reference')
    return identity


def control_payload(job, payload, *, root=None, source=None, inventory=None, source_facts=None, version=2, resolution_evidence=None):
    """Resolve structured choices; optional row evidence keeps integrity failures strict."""
    if type(version) is not int or version not in (1,2):
        raise ValueError('Unsupported candidate reference version')
    def resolve(identity):
        try:return resolve_reference(root,job,identity,source=source,source_facts=source_facts,version=version,
            resolution_evidence=resolution_evidence)
        except ValueError as error:
            if (resolution_evidence is not None and not isinstance(error,UnresolvedCandidateReference)
                    and str(error) not in {'Candidate reference is outside this frozen scientific task',
                        'Use the listed scientific candidate reference','Candidate reference is ambiguous',
                        'Stopped candidate reference is ambiguous'}):raise
            return identity  # Unused scientific advice cannot veto its original.
    value=copy.deepcopy(payload)
    if job['role']=='W' and 'candidate_nominations' in value:
        from . import candidate_nominations
        value['candidate_nominations']=candidate_nominations.resolve(root,job,value['candidate_nominations'],source=source,inventory=inventory,source_facts=source_facts,version=version)
    if 'candidate_recommendation' in value:value['candidate_recommendation']=resolve(value['candidate_recommendation'])
    if (root is not None and 'prefix' in job.get('history',{})
            and isinstance(value.get('candidate_recommendation'),str)
            and re.fullmatch(r'[HWAE]\d{3,}-I\d{3,}',value['candidate_recommendation'])):
        if source_facts is not None and 'candidate_rows' in source_facts:
            matches=[row['observation']['id'] for row in source_facts['candidate_rows'].values()
                if row.get('origin_identity')==job['history']['prefix']['branch']
                and (row.get('binding') or {}).get('implementation_id')==value['candidate_recommendation']]
            match=matches[0] if len(matches)==1 else None
        else:
            from . import accepted_prefix
            match=accepted_prefix.candidate_for_implementation(root,accepted_prefix.for_job(job),value['candidate_recommendation'])
        if match is not None:
            value['candidate_recommendation']=(original_id(source.origin_identity,match)
                if source is not None and source.inherited else match)
    return value
