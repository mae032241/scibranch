"""Explicit managed result declarations projected into existing candidate bindings."""
import math
from pathlib import Path

from . import contracts as c
from . import experiments as e


def observed_metrics(result):
    """Select unique finite measurements from an already loaded result."""
    if not isinstance(result, dict) or not isinstance(result.get('metrics'), list):
        return {}
    sources = result.get('metric_sources', [])
    static = {item['name'] for item in sources
        if isinstance(item, dict) and isinstance(item.get('name'), str)
        and item.get('source') == 'cli_declared'} if isinstance(sources, list) else set()
    observed = {}
    seen = set()
    metrics = result['metrics']
    for item in metrics:
        if not isinstance(item, dict):
            continue
        name = item.get('name')
        if not isinstance(name, str) or not name or name in static:
            continue
        if name in seen:
            observed.pop(name, None)
            continue
        seen.add(name)
        value = item.get('value')
        try:
            finite = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            finite = False
        if finite:
            observed[name] = item
    return observed


def adjudicate_candidate(existing, request, *, observed_metrics, merge):
    """Compare candidate fields, returning a complete compatible copy or one conflict.

    Owners validate artifact membership and uniqueness. Only an unsealed merge
    may fill absent fields; frozen declarations must already match the request.
    """
    artifact=request['artifact']
    def conflict(code):return None,dict(artifact=artifact,code=code)
    if existing is not None:
        if existing.get('artifact')!=artifact:return conflict('artifact_conflict')
        for field in ('label','metric'):
            if field not in request:continue
            current=existing.get(field)
            if current!=request[field] and (not merge or current not in (None,'')):
                return conflict(field+'_conflict')
    if 'metric' in request and request['metric'] not in observed_metrics:
        return conflict('metric_unavailable')
    declaration=dict(existing) if existing is not None else dict(artifact=artifact)
    declaration.update(request)
    return declaration,None


def identity(row, candidate):
    matches=[index for index, item in enumerate(declarations(row), 1) if item==candidate]
    if len(matches)!=1:
        raise ValueError('Candidate has no unique original declaration')
    return f'local-{row["scope"]["step"]:03d}-{row["call_id"]}-{matches[0]:03d}'


def protocol(interface):
    if 'result_protocol' in interface:return interface['result_protocol']
    # Read-only compatibility for the exact previously published local binding.
    if interface.get('executor')=='local_execution:command' and type(interface.get('version')) is int and interface['version']==1:
        return e.LOCAL_RESULT_PROTOCOL
    return None


def sidecar_declarations(row):
    entries = row.get('candidate_registrations') or []
    if not isinstance(entries, list):
        return []
    result = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get('declaration'), dict):
            result.append(entry['declaration'])
    return result


def declarations(row):
    result=row.get('execution',{}).get('result') or {}
    members=result.get('candidates',[]) if isinstance(result,dict) else []
    base = members if isinstance(members,list) else []
    extra = sidecar_declarations(row)
    return [*base, *extra] if extra else base


def validate_registration(document, row, registration):
    """Compare a loaded registration original with its frozen projection."""
    if (not isinstance(document, dict) or document.get('version') != 1
            or document.get('call_id') != row['call_id'] or document.get('scope') != row['scope']
            or document.get('sequence') != registration['sequence']
            or document.get('declaration') != registration['declaration']):
        raise ValueError('Managed candidate registration differs from original')


def candidates(rows, *, diagnostics=None):
    result = []
    for row in rows:
        if row.get('result_protocol')!=e.LOCAL_RESULT_PROTOCOL:continue
        if row['status'] != 'known_success':continue
        declared = row.get('execution', {}).get('result') or {}
        if not isinstance(declared,dict):declared = {}
        outputs = row.get('outputs')
        metrics = declared.get('metrics') if isinstance(declared.get('metrics'), list) else []
        static_metrics = {item.get('name') for item in declared.get('metric_sources', [])
            if isinstance(item, dict) and item.get('source') == 'cli_declared'}
        metrics = [item for item in metrics if not isinstance(item, dict) or item.get('name') not in static_metrics]
        seen_artifacts = set()
        if declared.get('status') == 'available':
            decl_list = declared.get('candidates', [])
            if not isinstance(decl_list,list):
                if diagnostics is not None:diagnostics.append(dict(call_id=row['call_id'],code='declared_candidate_mapping_invalid'))
            else:
                for candidate in decl_list:
                    valid=(isinstance(candidate,dict) and isinstance(candidate.get('artifact'),str)
                        and isinstance(declared.get('metrics'),list) and isinstance(outputs,list))
                    matching_outputs=[item for item in outputs if isinstance(item,dict) and isinstance(item.get('name'),str)
                        and 'artifacts/'+item['name']==candidate['artifact']] if valid else []
                    declared_outputs=declared.get('outputs')
                    valid=(valid and isinstance(declared_outputs,list) and len(matching_outputs)==1
                        and sum(isinstance(item,dict) and item.get('path',)==candidate['artifact'] for item in declared_outputs)==1
                        and sum(isinstance(item,dict) and item.get('artifact')==candidate['artifact'] for item in decl_list)==1)
                    if not valid:
                        if diagnostics is not None:diagnostics.append(dict(call_id=row['call_id'],code='declared_candidate_mapping_invalid'))
                        continue
                    matching_metrics=[item for item in metrics if isinstance(item,dict)
                        and isinstance(candidate.get('metric'),str) and item.get('name')==candidate['metric']]
                    metric=matching_metrics[0] if len(matching_metrics)==1 else {}
                    value=metric.get('value')
                    try:finite=type(value) in (int,float) and math.isfinite(value)
                    except OverflowError:finite=False
                    if not finite:
                        metric={};value=None
                        if 'metric' in candidate and diagnostics is not None:
                            diagnostics.append(dict(call_id=row['call_id'],code='declared_candidate_metric_unknown'))
                    artifact=matching_outputs[0]
                    seen_artifacts.add(candidate['artifact'])
                    result.append(dict(id=identity(row, candidate), label=candidate.get('label'), implementation=None,
                        evaluation_key=metric.get('evaluation_key'), metric=value, direction=metric.get('direction'), status='ok',
                        evidence=[row['completed'], artifact]))
        extra_decls = sidecar_declarations(row)
        for candidate in extra_decls:
            valid = isinstance(candidate, dict) and isinstance(candidate.get('artifact'), str) and isinstance(outputs, list)
            matching_outputs = [item for item in outputs if isinstance(item, dict) and isinstance(item.get('name'), str)
                and 'artifacts/' + item['name'] == candidate['artifact']] if valid else []
            valid = (valid and len(matching_outputs) == 1 and candidate['artifact'] not in seen_artifacts
                and sum(isinstance(item, dict) and item.get('artifact') == candidate['artifact'] for item in extra_decls) == 1)
            if not valid:
                if diagnostics is not None:diagnostics.append(dict(call_id=row['call_id'], code='declared_candidate_mapping_invalid'))
                continue
            matching_metrics = [item for item in metrics if isinstance(item, dict)
                and isinstance(candidate.get('metric'), str) and item.get('name') == candidate['metric']]
            metric = matching_metrics[0] if len(matching_metrics) == 1 else {}
            value = metric.get('value')
            try:finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:finite = False
            if not finite:
                metric = {};value = None
                if 'metric' in candidate and diagnostics is not None:
                    diagnostics.append(dict(call_id=row['call_id'], code='declared_candidate_metric_unknown'))
            artifact = matching_outputs[0]
            seen_artifacts.add(candidate['artifact'])
            result.append(dict(id=identity(row, candidate), label=candidate.get('label'), implementation=None,
                evaluation_key=metric.get('evaluation_key'), metric=value, direction=metric.get('direction'), status='ok',
                evidence=[row['completed'], artifact]))
    return result


def sources(root, fact, candidate_id, *, source=None):
    """Resolve only a declared managed candidate, from its exact sealed call archive."""
    from . import originals, candidate_refs
    if source is None:
        source = originals.node(root, fact['managed_calls'][0]['scope']['step']) if fact.get('managed_calls') else None
    raw_id = candidate_refs.original_id(source.origin_identity, candidate_id) if source is not None else candidate_id
    def retained(proof):
        bound=dict(path=proof['snapshot'],size_bytes=proof['size_bytes'],
            **{key:proof[key] for key in ('file_stat',) if key in proof})
        return originals.resolve_ref(source,bound)
    matches = [(row, item) for row in fact.get('managed_calls', [])
        for item in declarations(row)
        if isinstance(item,dict) and isinstance(item.get('artifact'),str) and identity(row,item)==raw_id]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('Managed candidate identity is ambiguous')
    row, declaration = matches[0]
    if 'result_protocol' not in row:
        from . import history
        accepted=c.read(retained(row['accepted']))
        row=dict(row,result_protocol=protocol(history._execution_interface(root,accepted)))
    observed = [item for item in candidates([row]) if item['id'] == raw_id]
    if len(observed) != 1 or not any(dict(item,id=raw_id)==observed[0] for item in fact['candidates'] if item['id']==candidate_id):
        raise ValueError('Managed candidate differs from declared sealed result')
    accepted = c.read(retained(row['accepted']))
    completed = c.read(retained(row['completed']))
    return source_from_originals(row, declaration, candidate_id, accepted, completed,
        original_root=source.original_root)


def source_from_originals(row, declaration, candidate_id, accepted, completed, *, original_root):
    """Build delivery slots from owner-loaded originals, without additional IO."""
    if 'entry' not in accepted and 'code_version' not in accepted:
        raise ValueError('Managed delivery requires retained experiment inputs')
    def proof(item):
        if item.get('retention') != 'archived':
            raise ValueError('Managed delivery original is not archived')
        return dict(path=item['snapshot'],size_bytes=item['size_bytes'],
            **{key:item[key] for key in ('file_stat',) if key in item})
    # Input names come from the accepted snapshot inventory, never basename matching.
    objects = {}
    for item in accepted['snapshot_files']:
        matches = [p for p in row['originals'] if Path(original_root) / p['path'] == (Path(item['path']) if 'code_version' in accepted
                else Path(accepted['cwd']) / item['name'])]
        if len(matches) != 1 or any(matches[0][key] != item[key] for key in ('size_bytes',)):
            raise ValueError('Managed delivery input differs from accepted snapshot')
        objects['inputs/' + item['name']] = proof(matches[0])
    selected_name=declaration['artifact'].removeprefix('artifacts/')
    for item in row['outputs']:
        if item['name']==selected_name:objects['outputs/' + item['name']] = proof(item)
    completed_declarations = (completed.get('result') or {}).get('candidates', []) if isinstance(completed.get('result'), dict) else []
    sidecar_list = sidecar_declarations(row)
    all_declarations = [*(completed_declarations if isinstance(completed_declarations, list) else []), *sidecar_list]
    if sum(item == declaration for item in all_declarations) != 1:
        raise ValueError('Managed candidate differs from completed result')
    registrations = [item for item in row.get('candidate_registrations', [])
        if item.get('declaration') == declaration]
    registration = None
    if registrations:
        if len(registrations) != 1 or not isinstance(registrations[0].get('proof'), dict):
            raise ValueError('Managed candidate registration original unavailable')
        registration = proof(registrations[0]['proof'])
    objects['artifact'] = objects['outputs/' + declaration['artifact'].removeprefix('artifacts/')]
    replay = {}
    entry = accepted.get('entry', accepted.get('code_version', {}).get('entry'))
    if entry is not None:replay['entry'] = entry
    if isinstance(accepted.get('arguments'), list):
        replay['arguments'] = list(accepted['arguments'])
    elif 'command' in accepted and 'script_index' in accepted:
        replay['arguments'] = accepted['command'][accepted['script_index'] + 1:]
    return dict(candidate_id=candidate_id, status='audit_pending',
        **(dict(registration=registration) if registration is not None else {}),
        ledger=proof(row['completed']), objects=objects,
        context=dict(kind='managed_local_result', call_id=row['call_id'],
            **(dict(replay=replay) if replay else {}),
            **(dict(source_code_version=dict(accepted['code_version']),
                accepted={key:row['accepted'][key] for key in ('path','size_bytes')}) if 'code_version' in accepted else {}),
            candidate=declaration, metrics=(completed.get('result') or {}).get('metrics', []),
            **(dict(metric_sources=completed['result']['metric_sources'])
                if isinstance(completed.get('result'), dict) and 'metric_sources' in completed['result'] else {}),
            limitation='Declared public measurements; scientific validity and target optimality are not qualified.'))
