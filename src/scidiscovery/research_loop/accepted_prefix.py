"""Branch-owned accepted scientific navigation, advanced by one sealed node.

The descriptor is a fixed reference, not a serialized prefix. Membership is a
point lookup; historical science is opened only when its exact key is requested.
Public files contain science and logical navigation, never private proof rows.
"""
from pathlib import Path
import json
import os
import re
from urllib.parse import quote

VERSION = 1
PUBLIC = 'host-history/accepted-public'
MEMBERS = 'host-history/accepted-members'
PENDING = 'host-history/accepted-pending.json'
# Ordinary authored rows shown in index.json; candidates and evidence are extra.
INDEX_IMPLEMENTATIONS = 32
IMPLEMENTATION_PAGE = 'implementations.json'


def empty(root, settings):
    return dict(version=VERSION,branch=dict(goal_id=settings['goal_id'],
        settings_ref=dict(path=str(Path(root).absolute()/'settings.json'))),
        tip=None,visibility_root=dict(path=PUBLIC+'/'+settings['goal_id']),cutoff=0,count=0)


def _view_key(prefix):
    path=Path(_relative(prefix['visibility_root']['path']))
    if path.parent.as_posix()!=PUBLIC or not re.fullmatch(r'[A-Za-z0-9._-]+',path.name):
        raise ValueError('Exact branch-owned public namespace required')
    return path.name


def _relative(value):
    from . import originals
    return originals.relative(value)


def research_note_files(node):
    """Consume the exact published node manifest; never discover note files."""
    rows=node.get('research_note_files',[])
    if not isinstance(rows,list):raise ValueError('Exact authored note manifest required')
    seen=set()
    for row in rows:
        if (not isinstance(row,dict) or set(row)!={'path','size_bytes'}
                or not isinstance(row['path'],str) or re.fullmatch(
                    r'research-notes/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/(?:note\.json|original\.raw)',row['path']) is None
                or type(row['size_bytes']) is not int or row['size_bytes']<0 or row['path'] in seen):
            raise ValueError('Exact authored note manifest required')
        seen.add(row['path'])
    return rows


def implementation_files(node):
    """Use exact artifact entries supplied by the accepted manifest owner."""
    result=[];seen=set();ids=set()
    for row in node.get('implementations',[]):
        # Older frozen inventories have labels only; do not reopen their seals
        # or guess a file from that display label.
        if 'path' not in row and 'size_bytes' not in row:continue
        path=_relative(row['path'])
        if (not path.startswith('artifacts/') or path=='artifacts/'
                or re.fullmatch(r'[HWAE][0-9]{3,}-I[0-9]{3,}',row['id']) is None
                or type(row['size_bytes']) is not int or row['size_bytes']<0
                or path in seen or row['id'] in ids):
            raise ValueError('Exact public implementation inventory required')
        seen.add(path);ids.add(row['id']);result.append(row)
    return result


def _material_nav_path(step,path):
    # Keep the established public history names, including for new task views.
    prefix=f'inputs/parents/{step:03d}/'
    tail=path.removeprefix(prefix)
    if re.match(r'inputs/parents/[^/]+/experiments(?:/|$)',path):
        from . import originals
        try:originals.relative(path)
        except ValueError:return None
        managed=originals.managed_material_parts(path)
        if managed is None or managed[0]!=step:return None
        _,call,name=managed
        return f'artifacts/experiments/{call}/artifacts/{name}'
    return tail


def visibility(root, prefix):
    if (prefix.get('version')!=VERSION
            or type(prefix.get('count')) is not int or prefix['count']<0
            or type(prefix.get('cutoff')) is not int or prefix['cutoff']<0):
        raise ValueError('Exact accepted scientific prefix required')
    path=Path(root)/PUBLIC/_view_key(prefix)
    if path.is_symlink() or path.resolve()!=path.absolute() or not path.is_dir():
        raise ValueError('Accepted public visibility root is unavailable')
    return path


def initialize(root, *, search_seed, identity_root=None):
    from . import contracts as c
    prefix=empty(root,c.settings(root))
    path=Path(root)/prefix['visibility_root']['path']
    path.mkdir(parents=True,exist_ok=True)
    (Path(root)/MEMBERS/_view_key(prefix)/'logical').mkdir(parents=True,exist_ok=True)
    _write_once(Path(root)/MEMBERS/_view_key(prefix)/'candidate-short-alias-version.json',dict(version=1))
    snapshot=Path(root)/'host-history/breadth-initial.json'
    _write_once(snapshot,search_seed)
    _publish_breadth(path,search_seed,branch=prefix['branch'])
    origin=dict(goal_id=c.settings(root)['goal_id'],settings_ref=dict(path=str(
        Path(identity_root if identity_root is not None else root).absolute()/'settings.json')))
    return dict(origin_identity=origin,path='host-history/breadth-initial.json',size_bytes=snapshot.stat().st_size)


def _member_path(root, prefix, origin, step):
    from . import originals
    if type(step) is not int or step<=0:raise ValueError('Exact scientific member step required')
    return Path(root)/MEMBERS/_view_key(prefix)/originals.identity_key(origin)/f'{step:03d}.json'


def member(root, prefix, step, *, origin=None):
    """Read one already accepted membership record, including its branch cut."""
    from . import contracts as c
    visibility(root,prefix)
    if origin is None:
        binding_path=Path(root)/MEMBERS/_view_key(prefix)/'logical'/f'{step:03d}.json'
        if not binding_path.exists() and not binding_path.is_symlink():
            raise FileNotFoundError('Scientific member is absent from this branch')
        binding=c.read(c.regular(binding_path))
        origin=binding['origin_identity']
    member_path=_member_path(root,prefix,origin,step)
    if not member_path.exists() and not member_path.is_symlink():
        raise FileNotFoundError('Scientific member is absent from this branch')
    value=c.read(c.regular(member_path))
    if (value.get('branch')!=prefix['branch'] or value.get('origin_identity')!=origin
            or value.get('step')!=step or not 0<value.get('ordinal',0)<=prefix['count']
            or step>prefix['cutoff']):
        raise ValueError('Scientific member is outside its accepted branch prefix')
    return value


def current(root):
    from . import accepted_budget
    return accepted_budget.read(root)['prefix']


def for_job(job):
    prefix=job.get('history',{}).get('prefix')
    if not isinstance(prefix,dict) or prefix.get('version')!=VERSION:
        raise ValueError('Scientific job has no current accepted prefix descriptor')
    return prefix


def navigation_manifest(node, accepted):
    """Use the private exact manifest, retaining old inline inventories."""
    return dict(node,**accepted.get('navigation_facts',{}))


def research_file(node, accepted):
    """Return the exact external research sidecar, or the legacy inline form."""
    if 'research_ref' not in accepted and isinstance(node.get('research'),dict):return None
    reference=accepted.get('research_ref')
    if (node.get('research')!='research.json' or not isinstance(reference,dict)
            or set(reference)!={'path','size_bytes'} or reference['path']!='research.json'
            or type(reference['size_bytes']) is not int or reference['size_bytes']<0):
        raise ValueError('Exact accepted research sidecar required')
    return reference


def navigation_files(node, accepted):
    """Return exact bounded public views; older nodes keep their stored form.

    ``implementations_next_page`` exists only when authored rows overflowed the
    index; it is written once at commit and retained by fork like the others.
    """
    result={}
    for field,name in (('execution_facts','execution-facts.json'),('research_notes','research-notes.json'),
            ('memo_memory','memo-memory.json'),('implementations_next_page',IMPLEMENTATION_PAGE)):
        reference=accepted.get(field+'_ref')
        if reference is None and not isinstance(node.get(field),str):continue
        if (node.get(field)!=name or not isinstance(reference,dict)
                or set(reference)!={'path','size_bytes'} or reference['path']!=name
                or type(reference['size_bytes']) is not int or reference['size_bytes']<0):
            raise ValueError('Exact accepted navigation sidecar required')
        result[field]=reference
    if 'implementation_page_count' in node or 'implementation_page_refs' in accepted:
        count=node.get('implementation_page_count')
        pages=accepted.get('implementation_page_refs')
        if (type(count) is not int or count<2 or 'implementations_next_page' not in result
                or not isinstance(pages,list) or len(pages)!=count-1):
            raise ValueError('Incomplete accepted implementation page manifest')
        for number,ref in enumerate(pages,2):
            name=f'implementations-{number}.json'
            if (not isinstance(ref,dict) or set(ref)!={'path','size_bytes'} or ref['path']!=name
                    or type(ref['size_bytes']) is not int or ref['size_bytes']<=0):
                raise ValueError('Invalid accepted implementation page reference')
            result[name]=ref
    return result


def navigation(root, prefix, step=None, *, origin=None):
    """Supply existing host readers with facts from their exact accepted owner."""
    from . import contracts as c
    tip=prefix['tip'] if step is None else None
    if step is None and tip is None:return None
    accepted=member(root,prefix,tip['step'] if tip else step,
        origin=tip['origin_identity'] if tip else origin)
    index=visibility(root,prefix)/_relative(accepted['navigation']['path'])
    node=c.read(c.regular(index))
    result=navigation_manifest(node,accepted)
    references=navigation_files(node,accepted)
    research_reference=research_file(node,accepted)
    if research_reference is not None:references['research']=research_reference
    # The private manifest already holds the complete implementation list;
    # its public overflow page is for scientific readers, not host selection.
    for field,reference in references.items():
        if field not in ('execution_facts','research_notes','research'):continue
        path=c.regular(index.parent/reference['path'])
        if path.stat().st_size!=reference['size_bytes']:
            raise ValueError('Accepted navigation sidecar changed its declared size')
        result[field]=c.read(path)
    if isinstance(result.get('research'),dict):
        current_ref=dict(path='inputs/history/'+(Path(accepted['navigation']['path']).parent/'research.json').as_posix(),
            pointer='/candidate_memory') if research_reference is not None else dict(
                path='inputs/history/'+accepted['navigation']['path'],pointer='/research/candidate_memory')
        result['research']=resolve_research(root,prefix,result['research'],current_ref=current_ref)
    return result


def resolve_research(root, prefix, research, *, current_ref=None, observe=None):
    """Acquire the one exact content page from this already selected prefix."""
    from . import contracts as c,research_memory
    def load(reference):
        path=reference['path'].removeprefix('inputs/history/')
        step=int(Path(path).parent.name)
        accepted=member(root,prefix,step)
        index=accepted['navigation']['path']
        expected=(Path(index).parent/'research.json').as_posix()
        if path==expected:
            proof=accepted.get('research_ref')
            if (not isinstance(proof,dict) or set(proof)!={'path','size_bytes'}
                    or proof['path']!='research.json' or type(proof['size_bytes']) is not int):
                raise ValueError('Memory content page has no accepted exact sidecar')
        elif path==index:
            proof=accepted['navigation']
        else:raise ValueError('Memory reference is outside its exact accepted member')
        target=c.regular(visibility(root,prefix)/_relative(path))
        if observe is not None:observe(target)
        if target.stat().st_size!=proof['size_bytes']:
            raise ValueError('Accepted memory content page changed its declared size')
        return c.read(target)
    return research_memory.resolve(research,load=load,current_ref=current_ref)


def _key_file(base, value):
    encoded='key-'+quote(value,safe='')
    return Path(base).joinpath(*[encoded[index:index+100] for index in range(0,len(encoded),100)])/'value.json'


def candidate(root, prefix, identity, *, allow_short=True, short_first=False):
    """Read one exact accepted candidate and its saved material binding."""
    from . import accepted_budget,accepted_search,contracts as c
    from . import candidate_refs
    def exact():
        alias=_key_file(Path(root)/MEMBERS/_view_key(prefix)/'candidate-aliases',identity)
        resolved=c.read(c.regular(alias))['candidate_id'] if alias.exists() else identity
        row=accepted_budget.search_row(root,accepted_search.key('candidate',resolved))
        if row is not None:
            member(root,prefix,row['first_step'],origin=row.get('origin_identity'))
        return row
    if not short_first and (row:=exact()) is not None:return row
    short = candidate_refs.short_handle(identity) if allow_short else None
    if short is not None:
        coverage=Path(root)/MEMBERS/_view_key(prefix)/'candidate-short-alias-version.json'
        if prefix['count'] and not coverage.exists():
            raise candidate_refs.UnresolvedCandidateReference('Short candidate reference is unavailable for this older prefix; use the full listed scientific reference')
        if coverage.exists() and c.read(c.regular(coverage)) != dict(version=1):
            raise ValueError('Candidate short reference index version changed')
        path = _key_file(Path(root)/MEMBERS/_view_key(prefix)/'candidate-short-aliases',short)
        matches = []
        if path.exists():
            for entry in c.read(c.regular(path))['candidates']:
                if entry['first_step'] > prefix['cutoff']:
                    continue
                row = accepted_budget.search_row(root,accepted_search.key('candidate',entry['candidate_id']))
                if row is None:
                    raise ValueError('Candidate short reference lost its accepted original')
                try:
                    member(root,prefix,row['first_step'],origin=row.get('origin_identity'))
                except FileNotFoundError as error:
                    raise ValueError('Candidate short reference lost its accepted original') from error
                matches.append(row)
        if len(matches) > 1:
            raise candidate_refs.UnresolvedCandidateReference('Candidate reference is ambiguous')
        if matches:
            return matches[0]
    if short_first and (row:=exact()) is not None:return row
    raise ValueError('Candidate reference is outside this frozen scientific task')


def _publish_candidate_alias(root, prefix, public, canonical, *, first_step):
    """Keep point-addressed call aliases and the first two distinct producers."""
    from . import candidate_refs,contracts as c
    base=Path(root)/MEMBERS/_view_key(prefix)
    _write_once(_key_file(base/'candidate-aliases',public),dict(candidate_id=canonical))
    for short in candidate_refs.short_aliases(public):
        path=_key_file(base/'candidate-short-aliases',short)
        rows=c.read(c.regular(path))['candidates'] if path.exists() else []
        if any(row['candidate_id']==canonical for row in rows):continue
        rows=sorted([*rows,dict(candidate_id=canonical,first_step=first_step)],
            key=lambda row:(row['first_step'],row['candidate_id']))[:2]
        c.write(path,dict(candidates=rows))


def candidate_for_implementation(root,prefix,identity):
    from . import contracts as c
    path=_key_file(Path(root)/MEMBERS/_view_key(prefix)/'implementation-candidates',identity)
    if not path.exists():return None
    value=c.read(c.regular(path))
    return value['candidate_id'] if value['count']==1 else None


def original_candidates(source, job, identities):
    """Produce addressed candidate facts from the transported immutable cut.

    A later fork retains the same ordered originals under another namespace.
    Neither the consuming head nor mutable candidate indexes are consulted.
    """
    from . import candidate_refs, contracts as c, originals
    prefix=for_job(job)
    if not identities or prefix['count']==0:return {}
    count=prefix['count'];cutoff=prefix['cutoff'];tip=prefix['tip']
    if (type(count) is not int or count<0 or type(cutoff) is not int or cutoff<0
            or not isinstance(tip,dict)):
        raise ValueError('Exact accepted scientific prefix required')
    def load(owner,reference):
        if owner.inherited:
            path=Path(reference['path'])
            if path.is_absolute():
                path=path.relative_to(owner.original_root)
            if (originals.identity_key(owner.origin_identity),path.as_posix()) not in owner._index:
                raise ValueError('Inherited candidate record is outside its retained original closure')
        return c.read(originals.resolve_ref(owner,reference))
    transported={};transport_snapshot=None
    def bound_owner(owner,reference):
        nonlocal transport_snapshot
        identity=reference.get('origin_identity',owner.origin_identity)
        if not owner.inherited and identity!=owner.origin_identity:
            key=originals.identity_key(identity)
            if key not in transported:
                if transport_snapshot is None:
                    manifest=originals._manifest(owner.storage_root)
                    if manifest is None:raise ValueError('Original instance is not bound in this fork')
                    transport_snapshot=originals._source_snapshot(owner.storage_root,manifest)
                transported[key]=originals._snapshot_source(
                    Path(owner.storage_root)/originals.FORK_DIRECTORY,transport_snapshot,identity,owner.step)
            if transported[key].origin_identity!=identity:
                raise ValueError('Original instance identity changed in this fork')
            return transported[key]
        return originals.source_for_ref(owner,reference)
    # Only complete artifact handles fix the observation's producer. A raw ID
    # can look like W099-C001, and a W001-I001 binding can first appear in W2.
    producers=[re.fullmatch(r'[HWAE]([0-9]{3,})-C[0-9]{3,}/artifacts/.+',item)
        for item in identities]
    steps={int(match[1]) for match in producers} if all(producers) else None
    retained=source.snapshot.prefix_entries if source.snapshot is not None else ()
    events=[]
    if retained:
        entries=retained[:count]
        if len(entries)!=count:
            raise ValueError('Inherited candidate inputs lost their accepted prefix')
        last=entries[-1]
        owner=bound_owner(source,last['member_ref'])
        terminal=load(owner,last['member_ref'])
        for ordinal,entry in enumerate(entries,1):
            if steps is None or entry['step'] in steps:
                events.append((ordinal,entry['step'],entry['scientific_event']))
    else:
        # Exact local originals and older explicit source bindings retain the
        # original namespace. This fallback reads immutable point records only.
        owner=bound_owner(source,dict(origin_identity=prefix['branch'],path='settings.json'))
        base=f'{MEMBERS}/{_view_key(prefix)}'
        terminal=load(owner,dict(path=f'{base}/{originals.identity_key(tip["origin_identity"])}/{tip["step"]:03d}.json'))
        targeted={step for step in (steps or ()) if 0<step<=cutoff and step<job['step']}
        legacy_logical=(steps is not None and owner.inherited and any(
            not owner._index.get((originals.identity_key(prefix['branch']),f'{base}/logical/{step:03d}.json'))
            for step in targeted))
        if steps is None or legacy_logical:
            bindings=((ordinal,load(owner,dict(path=f'{base}/ordinals/{ordinal:09d}.json')))
                for ordinal in range(1,count+1))
        else:
            bindings=[]
            for step in sorted(targeted):
                relative=f'{base}/logical/{step:03d}.json'
                if not owner.inherited:
                    path=Path(owner.storage_root)/relative
                    if not path.exists() and not path.is_symlink():continue
                binding=load(owner,dict(path=relative))
                bindings.append((None,dict(binding,step=step)))
        for ordinal,binding in bindings:
            if steps is not None and binding['step'] not in steps:continue
            member=load(owner,dict(path=f'{base}/{originals.identity_key(binding["origin_identity"])}/{binding["step"]:03d}.json'))
            if ordinal is None:ordinal=member.get('ordinal')
            if (member.get('branch')!=prefix['branch'] or member.get('ordinal')!=ordinal
                    or type(ordinal) is not int or not 0<ordinal<=count
                    or member.get('origin_identity')!=binding['origin_identity'] or member.get('step')!=binding['step']):
                raise ValueError('Inherited candidate member lost its exact ordinal binding')
            reference=member['scientific_event']
            events.append((ordinal,member['step'],dict(reference,
                origin_identity=reference.get('origin_identity',owner.origin_identity))))
    if (terminal.get('ordinal')!=count or any(terminal.get(field)!=tip.get(field)
            for field in ('origin_identity','step','seal_ref','navigation'))):
        raise ValueError('Inherited candidate inputs lost their exact frozen prefix')
    rows={};addressed=set(identities)
    addressed.update(candidate_refs.original_id(source.origin_identity,item) for item in identities)
    shorts={candidate_refs.short_handle(item) for item in addressed}-{None}
    for ordinal,step,reference in events:
        if not 0<ordinal<=count or not 0<step<=cutoff or step>=job['step']:
            raise ValueError('Inherited candidate member crosses its frozen input cut')
        event=load(bound_owner(source,reference),reference)
        if event.get('kind')!='scientific_seal' or event.get('step')!=step:
            raise ValueError('Inherited candidate member lost its exact scientific event')
        for name,change in event['index_updates'].items():
            if not name.startswith('search/candidate/'):continue
            row=change['current'];identity=row['observation']['id']
            if row.get('origin_identity')!=prefix['branch']:
                identity=candidate_refs.origin_candidate(row['origin_identity'],identity)
                row=dict(row,observation=dict(row['observation'],id=identity))
            public=row.get('public_reference',identity)
            implementation=((row.get('binding') or {}).get('implementation_id')
                if row.get('origin_identity')==prefix['branch'] else None)
            if (identity in addressed or public in addressed or implementation in addressed
                    or shorts.intersection(candidate_refs.short_aliases(public))):
                if not 0<row['first_step']<=step:
                    raise ValueError('Inherited candidate lost its exact observed producer')
                rows[identity]=row
    return rows


def original_short_alias_coverage(source, job):
    """Read the original marker, retaining unknown coverage in older transports."""
    from . import contracts as c, originals
    prefix=for_job(job)
    if not prefix['count']:return True
    captured=False;coverage=None
    if source.inherited:
        entries=source._index.get((originals.identity_key(source.origin_identity),
            f'jobs/{source.step:03d}.json'),())
        if len(entries)==1 and 'candidate_short_alias_coverage' in entries[0]:
            saved=entries[0]['candidate_short_alias_coverage']
            if (not isinstance(saved,dict) or set(saved)!={'version','branch','namespace','covered'}
                    or type(saved['version']) is not int or saved['version']!=1
                    or saved['branch']!=prefix['branch']
                    or saved['namespace']!=_view_key(prefix)
                    or saved['covered'] is not None and type(saved['covered']) is not bool):
                raise ValueError('Candidate short reference coverage lost its exact original prefix')
            captured=True;coverage=saved['covered']
    relative=f'{MEMBERS}/{_view_key(prefix)}/candidate-short-alias-version.json'
    reference=dict(path=relative,origin_identity=prefix['branch'])
    owner=originals.source_for_ref(source,reference)
    if owner.inherited:
        present=bool(owner._index.get((originals.identity_key(prefix['branch']),relative)))
        if captured:
            if present!=(coverage is True):
                raise ValueError('Candidate short reference coverage contradicts its retained marker')
            if not present:return coverage
        if not present:
            return None  # Earlier fork closures did not copy this marker.
        path=originals.resolve_ref(owner,reference)
    else:
        path=Path(owner.storage_root)/relative
        if not path.exists() and not path.is_symlink():return False
    if c.read(c.regular(path))!=dict(version=1):
        raise ValueError('Candidate short reference index version changed')
    return True


def _research_memory_facts(root, prefix, job, payload, seal, observation, *, prior=None,note_references=None):
    """Resolve W-selected identities/references using this publication's facts."""
    from . import candidate_refs,generic_results,research_memory,contracts as c
    current=candidate_refs.references([dict(step=job['step'],role=job['role'],observation=observation)])
    candidates={}
    def add(choice, public):candidates[research_memory._identity(choice)]=public
    references=dict(note_references or {})
    assigned={row['path']:row for row in job.get('direct_materials',[])}
    assigned_origins={group['list_ref']['step']:group['list_ref']['origin_identity']
        for group in job.get('material_refs',[])}
    memory=(prior or {}).get('candidate_memory') or {}
    for row in research_memory.rows(memory,'candidates'):
        choice=row.get('candidate')
        if isinstance(choice,str):add(choice,choice)
    for row in [*research_memory.rows(memory,'candidates'),*research_memory.rows(memory,'clues'),
                *research_memory.rows(memory,'retained_negatives')]:
        for evidence in row.get('evidence',[]):
            reference=evidence.get('ref')
            if (isinstance(reference,str)
                    and re.fullmatch(r'inputs/parents/[0-9]{3,}/(?:artifacts|experiments)/.+',reference) is None):
                references[reference]=reference
    for row in (observation or {}).get('candidates',[]):
        public=current.get(row['id'],row['id']);add(row['id'],public);add(public,public)
    for call in (observation or {}).get('managed_calls',[]):
        for declaration in generic_results.declarations(call):
            if not isinstance(declaration,dict) or not isinstance(declaration.get('artifact'),str):continue
            identity=generic_results.identity(call,declaration)
            if identity not in current:continue
            add(dict(call_id=call['call_id'],artifact=declaration['artifact']),current[identity])
    authored=payload.get('research_memory')
    for row in research_memory.rows(authored,'candidates'):
        choice=row.get('candidate') if isinstance(row,dict) else None
        if not isinstance(choice,str) or research_memory._identity(choice) in candidates:continue
        try:fact=candidate(root,prefix,choice)
        except (ValueError,FileNotFoundError):continue
        add(choice,fact.get('public_reference',choice))
    from . import originals
    current_base=f'inputs/history/nodes/{originals.identity_key(prefix["branch"])}/{job["step"]:03d}/'
    local_prefix=f'inputs/parents/{job["step"]:03d}/'
    for index,row in enumerate(sorted(seal.get('materials',[]),key=lambda row:row['path']),1):
        path=row['path']
        if not path.startswith(local_prefix):continue
        artifact=_material_nav_path(job['step'],path)
        if artifact is None:raise ValueError('Sealed managed material path is malformed')
        public=current_base+artifact
        local=c.material_name(c.workspace(root,job['step']),row)
        for alias in (path,local,artifact,public,f'{job["role"]}{job["step"]:03d}-I{index:03d}'):
            references[alias]=public
        managed=originals.managed_material_parts(path)
        if managed is not None and managed[0]==job['step']:
            _,call,name=managed
            alias=f'work/retained-experiments/{call}/outputs/{name}'
            if row.get('source')==str(c.workspace(root,job['step'])/alias):
                references[alias]=public
    for row in [*job.get('global_materials',[]),*job.get('direct_refs',[]),
                *job.get('history',{}).get('files',[])]:
        path=row.get('path')
        if not isinstance(path,str) or not path.startswith('inputs/'):continue
        if re.fullmatch(r'inputs/parents/[0-9]{3,}/(?:artifacts|experiments)/.+',path):continue
        references[path]=path
    # The constant-prefix production binding has no per-file history list.
    # Resolve only the exact source nodes W cites, through accepted membership;
    # a matching directory prefix alone never makes evidence available.
    members={};nodes={}
    def accepted_node(number, *, origin=None):
        if number not in members:
            try:members[number]=member(root,prefix,number,origin=origin)
            except (ValueError,FileNotFoundError):members[number]=None
        accepted=members[number]
        if accepted is not None and number not in nodes:
            if 'navigation_facts' in accepted:
                nodes[number]=accepted['navigation_facts']
            else:
                nodes[number]=c.read(c.regular(visibility(root,prefix)/accepted['navigation']['path']))
        return accepted,nodes.get(number)
    for row in [*research_memory.rows(authored,'candidates'),*research_memory.rows(authored,'clues')]:
        for evidence in row.get('evidence',[]) if isinstance(row,dict) and isinstance(row.get('evidence'),list) else []:
            reference=evidence.get('ref') if isinstance(evidence,dict) else None
            if not isinstance(reference,str) or reference in references:continue
            artifact=re.fullmatch(r'(?:inputs/history/(nodes/[^/]+/([0-9]{3,})/)(artifacts/.+)|inputs/parents/([0-9]{3,})/((?:artifacts|experiments)/.+)|([HWAE])([0-9]{3,})-I([0-9]{3,}))',reference)
            match=re.fullmatch(r'inputs/history/(nodes/[^/]+/([0-9]{3,})/)(science\.json|scientific-original\.json|index\.json|research\.json|memo-memory\.json|execution-facts\.json|research-notes\.json|research-notes/[A-Za-z0-9._-]+/(?:note\.json|original\.raw))',reference)
            if artifact is None and match is None:continue
            parent_alias=artifact is not None and artifact[4] is not None
            if parent_alias:
                if reference not in assigned:continue
                navigation_path=_material_nav_path(int(artifact[4]),reference)
                if navigation_path is None:continue
                # The input owner already accepted this exact current binding.
                # A legacy label-only inventory has no published history alias.
                references[reference]=reference
            number=int((artifact[2] or artifact[4] or artifact[7]) if artifact else match[2])
            if not 0<number<job['step'] or number>prefix['cutoff']:continue
            if artifact:
                accepted,node=accepted_node(number,origin=assigned_origins.get(number) if parent_alias else None)
            else:
                if number not in members:
                    try:members[number]=member(root,prefix,number)
                    except (ValueError,FileNotFoundError):members[number]=None
                accepted=members[number]
            if accepted is None:continue
            parent=Path(accepted['navigation']['path']).parent.as_posix()+'/'
            if artifact:
                if artifact[1] is not None and artifact[1]!=parent:continue
                if not parent_alias:navigation_path=artifact[3]
                choices=[item for item in implementation_files(node)
                    if (item['id']==reference if artifact[6] else item['path']==navigation_path)
                    and (not parent_alias or item['size_bytes']==assigned[reference]['size_bytes'])]
                if len(choices)==1:
                    references[reference]='inputs/history/'+parent+choices[0]['path']
                continue
            if match[1]!=parent:continue
            if match[3] in {'execution-facts.json','research-notes.json','memo-memory.json'}:
                field=match[3].removesuffix('.json').replace('-','_')
                if accepted.get(field+'_ref',{}).get('path')!=match[3]:continue
            if match[3].startswith('research-notes/'):
                try:c.regular(visibility(root,prefix)/reference.removeprefix('inputs/history/'))
                except (OSError,ValueError):continue
            references[reference]=reference
    return dict(candidates=candidates,references=references)


def _material_binding(root, job, seal, observation, candidate_value):
    from . import contracts as c,generic_results,history
    step=job['step'];owner=job;owner_seal=seal
    implementation=candidate_value.get('implementation')
    if implementation is not None:
        match=re.fullmatch(r'history/nodes/([0-9]{3,})/artifacts/(.+)',implementation)
        if match is None:return None
        owner_step=int(match[1]);path=f'inputs/parents/{owner_step:03d}/artifacts/{match[2]}'
        if owner_step!=step:owner,_,owner_seal,_=history._source(root,owner_step,resolve_choices=False)
    else:
        declarations=[(call,item) for call in observation.get('managed_calls',[])
            for item in generic_results.declarations(call) if isinstance(item,dict)
            and isinstance(item.get('artifact'),str) and generic_results.identity(call,item)==candidate_value['id']]
        if len(declarations)!=1:return None
        call,item=declarations[0]
        outputs=[output for output in call.get('outputs',[]) if 'artifacts/'+output['name']==item['artifact']]
        if len(outputs)!=1:return None
        path=c.managed_material_path(job,call['call_id'],outputs[0]['name'])
    ordered=sorted(owner_seal['materials'],key=lambda item:item['path'])
    matches=[(index,item) for index,item in enumerate(ordered,1)
        if item['path']==path or (implementation is not None
            and _material_nav_path(owner['step'],item['path'])==f'artifacts/{match[2]}')]
    if len(matches)!=1:return None
    index,item=matches[0]
    return dict(material={key:value for key,value in item.items() if key!='file_stat'},
        implementation_id=f'{owner["role"]}{owner["step"]:03d}-I{index:03d}')


def _write_once(path, value):
    from . import contracts as c
    if path.exists() or path.is_symlink():
        if c.read(c.regular(path))!=value:raise ValueError('Accepted public navigation changed')
    else:
        c.write(path,value);path.chmod(0o400)


def _write_research_once(path, value, *, encoding=None):
    if encoding is None:return _write_once(path,value)
    if encoding!='compact-v1':raise ValueError('Unknown prepared research encoding')
    from . import atomic_files,contracts as c,research_memory
    data=research_memory.publication_bytes(value)
    if path.exists() or path.is_symlink():
        if c.regular(path).read_bytes()!=data:raise ValueError('Accepted public research bytes changed')
    else:
        atomic_files.replace_bytes(path,data);path.chmod(0o400)


def _public_entity(kind,row):
    fields={'mechanism':('mechanism_ref','ordinal','origin_ref','label','minimal_test','status',
        'source_step','source_role','original','planned_step','accepted_calls','remaining','next_remaining','participated_cycles'),
        'work':('work_ref','status','mechanism_refs','reason','source_a','selected_step','execution_step'),
        'candidate':('public_reference','first_step')}
    value={key:row[key] for key in fields[kind] if key in row}
    if kind=='candidate':
        value['observation']=dict(row['observation'],id=row.get('public_reference',row['observation']['id']))
    value['scope']='Accepted public navigation only; read original authored science for conclusions and limitations.'
    return value


def fork_seed(root,settings,*,search_seed,identity_root):
    """Freeze the selected task's declared public cut once, at child birth.

    The breadth table is already the selected input snapshot. Only previously
    accepted metadata from that same manifest's scientific events is copied;
    this does not interpret or replay the parent's scientific conclusions.
    """
    from . import contracts as c,originals,accepted_search,candidate_refs
    import copy
    root=Path(root)
    manifest=originals._manifest(root)
    frozen=manifest['cut']['history']['prefix']
    prefix=empty(identity_root,settings)
    prefix.update(tip=frozen['tip'],cutoff=frozen['cutoff'],count=frozen['count'])
    rows={}
    (root/prefix['visibility_root']['path']).mkdir(parents=True,exist_ok=True)
    public=visibility(root,prefix)
    source=originals.selected_source(root)
    for entry in manifest['prefix_entries']:
        owner=originals.for_origin(root,entry['origin_identity'],step=entry['step'])
        member_ref=entry['member_ref']
        member_owner=originals.source_for_ref(source,member_ref)
        old=c.read(originals.resolve_ref(member_owner,member_ref))
        event_ref=entry['scientific_event']
        event_owner=originals.source_for_ref(source,event_ref)
        event=c.read(originals.resolve_ref(event_owner,event_ref))
        if event.get('kind')!='scientific_seal' or event.get('step')!=entry['step']:
            raise ValueError('Fork member lost its exact accepted scientific event')
        originals.accepted_candidate_rows(rows,event['index_updates'])
        nav_ref=entry['navigation_ref']
        nav_owner=originals.source_for_ref(source,nav_ref)
        nav_path=originals.resolve_ref(nav_owner,nav_ref)
        nav=c.read(nav_path)
        inventory=navigation_manifest(nav,old)
        directory=public/Path(old['navigation']['path']).parent
        directory.mkdir(parents=True,exist_ok=True)
        seal=c.read(originals.source_record(owner,'result-identity.json'))
        for name,reference in (('science.json',seal['result_ref']),('scientific-original.json',seal['raw_ref'])):
            original=c.regular(originals.resolve_ref(owner,reference))
            target=directory/name
            if target.exists():
                if not target.samefile(original):raise ValueError('Fork scientific alias changed its original')
            else:os.link(original,target,follow_symlinks=False)
        for note in research_note_files(inventory):
            relative=note['path']
            note_ref=dict(path=(Path(nav_ref['path']).parent/relative).as_posix(),size_bytes=note['size_bytes'])
            original=c.regular(originals.resolve_ref(nav_owner,note_ref))
            target=directory/relative
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():
                if not target.samefile(original):raise ValueError('Fork authored note alias changed')
            else:os.link(original,target,follow_symlinks=False)
        for artifact in implementation_files(inventory):
            artifact_ref=dict(path=(Path(nav_ref['path']).parent/artifact['path']).as_posix(),
                size_bytes=artifact['size_bytes'])
            original=c.regular(originals.resolve_ref(nav_owner,artifact_ref))
            target=directory/artifact['path']
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():
                if not target.samefile(original):raise ValueError('Fork implementation alias changed')
            else:os.link(original,target,follow_symlinks=False)
        # Copy exact public bytes. A hydrated host view is never republished.
        target=directory/'index.json'
        if target.exists():
            if target.read_bytes()!=nav_path.read_bytes():raise ValueError('Fork public navigation changed')
        else:os.link(nav_path,target,follow_symlinks=False)
        research_ref=research_file(nav,old)
        if research_ref is None:
            _write_once(directory/'research.json',nav['research'])
        else:
            reference=dict(research_ref,path=(Path(nav_ref['path']).parent/research_ref['path']).as_posix())
            original=c.regular(originals.resolve_ref(nav_owner,reference))
            if original.stat().st_size!=research_ref['size_bytes']:
                raise ValueError('Fork research sidecar changed its declared size')
            target=directory/'research.json'
            if target.exists():
                if not target.samefile(original):raise ValueError('Fork research sidecar changed its original')
            else:os.link(original,target,follow_symlinks=False)
        for reference in navigation_files(nav,old).values():
            proof=dict(reference,path=(Path(nav_ref['path']).parent/reference['path']).as_posix())
            original=c.regular(originals.resolve_ref(nav_owner,proof))
            if original.stat().st_size!=reference['size_bytes']:
                raise ValueError('Fork navigation sidecar changed its declared size')
            target=directory/reference['path']
            if target.exists():
                if not target.samefile(original):raise ValueError('Fork navigation sidecar changed its original')
            else:os.link(original,target,follow_symlinks=False)
        value=dict(old,branch=prefix['branch'],storage_root=str(Path(identity_root)/originals.FORK_DIRECTORY),
            scientific_event=event_ref)
        _write_once(_member_path(root,prefix,value['origin_identity'],value['step']),value)
        _write_once(root/MEMBERS/_view_key(prefix)/'logical'/f'{value["step"]:03d}.json',
            dict(origin_identity=value['origin_identity']))
        _write_once(root/MEMBERS/_view_key(prefix)/'ordinals'/f'{value["ordinal"]:09d}.json',
            dict(origin_identity=value['origin_identity'],step=value['step']))
    snapshot_ref=manifest['cut']['history']['breadth_snapshot']
    mapping=originals.candidate_mapping_from_rows(rows,
        origin=snapshot_ref.get('origin_identity',source.origin_identity))
    inherited={}
    for name,row in rows.items():
        row=copy.deepcopy(row)
        if name.startswith('search/candidate/'):
            canonical=candidate_refs.origin_candidate(row['origin_identity'],row['observation']['id'])
            row['observation']['id']=canonical
            if row.get('parent') is not None:
                parent = candidate_refs.origin_candidate(row['origin_identity'], row['parent'])
                if accepted_search.key('candidate', parent) in rows:
                    row['parent'] = parent
            name=accepted_search.key('candidate',canonical)
            public=row.get('public_reference',canonical)
            _publish_candidate_alias(root,prefix,public,canonical,first_step=row['first_step'])
        parts=name.split('/',2)
        if len(parts)==3 and parts[1] in {'candidate','work'}:
            public=row.get('public_reference',parts[2]) if parts[1]=='candidate' else parts[2]
            _write_once(_key_file(visibility(root,prefix)/'entities'/parts[1],public),
                _public_entity(parts[1],row))
        inherited[name]=row
    search_seed=copy.deepcopy(search_seed)
    for field in ('current_candidate','a_recommended','historical_a_recommendation','actual_submission'):
        item=search_seed.get(field)
        if isinstance(item,dict) and item.get('candidate_id') is not None:
            item['candidate_id']=mapping.get(item['candidate_id'],item['candidate_id'])
    _write_once(root/MEMBERS/_view_key(prefix)/'candidate-short-alias-version.json',dict(version=1))
    return prefix,inherited,search_seed


def _publish_breadth(directory,summary,*,branch,candidate_references=None):
    from . import atomic_files,candidate_nominations,originals
    mechanisms=summary['table']['mechanisms']
    rows=[]
    base='inputs/history/nodes/'
    if mechanisms and all(row['source_origin_identity']==branch for row in mechanisms.values()):
        base+=originals.identity_key(branch)+'/'
    for ref in summary['table']['ordinals']:
        row=mechanisms[ref]
        origin=row['source_origin_identity']
        key=originals.identity_key(origin)
        original=f'inputs/history/nodes/{key}/{row["source_step"]:03d}/scientific-original.json'
        value=_public_entity('mechanism',dict(row,mechanism_ref=ref,original=original.removeprefix(base)))
        del value['scope']
        if origin==branch and value.get('origin_ref')==dict(goal_id=key,mechanism_ref=ref,
                source_step=row['source_step'],source_role=row['source_role']):
            del value['origin_ref']
        rows.append(value)
    page=dict(version=2)
    if rows:page['original_base']=base
    # These repeated fields are identical across the entire table, including
    # zero counts. Keep a single explicit value instead of implying a default.
    shared={}
    if len(rows)>1:
        for field in ('source_role','participated_cycles'):
            if field in rows[0] and all(field in row and row[field]==rows[0][field] for row in rows):
                shared[field]=rows[0][field]
                for row in rows:del row[field]
    if shared:page['mechanism_defaults']=shared
    page['mechanisms']=rows
    references={} if candidate_references is None else candidate_references
    nominations=candidate_nominations.source_table_projection(summary,lambda identity:references.get(identity,identity))
    page['nominations']={key:value for key,value in nominations.items() if value is not None and value!=[]}
    data=json.dumps(page,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n'
    atomic_files.replace_bytes(Path(directory)/'breadth-table.json',data.encode('utf-8'))


def _validate_publication_prefix(job, admitted, prefix, *, review_binding):
    """Keep local publication admission distinct from a frozen review context."""
    if admitted.get('prefix') != prefix:
        raise ValueError('Scientific output lost its admitted accepted prefix')
    if job.get('formal_review'):
        if (job.get('purpose') != 'formal_review' or admitted.get('purpose') != 'formal_review'
                or not isinstance(review_binding, dict)
                or job.get('history') != review_binding.get('history')):
            raise ValueError('Formal review publication lost its validated input boundary')
    elif for_job(job) != prefix:
        raise ValueError('Scientific output lost its admitted accepted prefix')



def _validate_prepared_owner(pending, *, head, seal):
    """Keep a prepared publication on its exact accepted input and output cut."""
    slot=head.get('current_job')
    if (not isinstance(slot,dict) or pending.get('version')!=VERSION
            or pending.get('step')!=slot.get('step')
            or pending.get('job_ref')!=slot.get('job_ref')
            or seal.get('job_ref')!=slot.get('job_ref')
            or pending.get('result_ref')!=seal.get('result_ref')
            or pending.get('node',{}).get('role')!=slot.get('role')
            or pending.get('member',{}).get('origin_identity')!=head['prefix']['branch']
            or pending.get('member',{}).get('step')!=slot.get('step')):
        raise ValueError('Prepared scientific publication changed its exact terminal owner')
    search_ref=pending['search_ref']
    if (search_ref.get('origin_identity')!=head['prefix']['branch']
            or search_ref.get('path')!=f'native-evidence/{slot["step"]:03d}/breadth-snapshot.json'
            or seal.get('breadth_snapshot')!=search_ref):
        raise ValueError('Prepared scientific publication changed its snapshot owner')
    if 'prepared_seal' in pending and pending['prepared_seal']!=seal:
        raise ValueError('Prepared scientific publication changed its original inputs')
    if slot.get('status')=='sealed':
        if (head['prefix']!=pending['prefix'] or slot.get('result_ref')!=pending['result_ref']
                or slot.get('output_search_ref')!=search_ref):
            raise ValueError('Prepared scientific publication changed its accepted output')
        return
    if (slot.get('status')!='terminal' or head.get('current_native') is not None
            or pending.get('previous')!=head['prefix']):
        raise ValueError('Prepared scientific publication changed its exact terminal owner')
    if 'prepared_seal' in pending:
        if (pending.get('terminal_job')!=slot
                or pending.get('previous_search_ref')!=head['search_ref']):
            raise ValueError('Prepared scientific publication changed its original inputs')
    elif (any(field in pending for field in ('terminal_job','previous_search_ref'))
            or head['search_ref']!=slot['input_search_ref']):
        raise ValueError('Legacy prepared publication lost its exact accepted input cut')


def _key_implementations(implementations, *, rows, summary, retained_memory, base):
    """Split public rows into index rows and ordinary authored overflow.

    Every role's task view grants ``artifacts/`` outputs, so each node's own
    non-experiment artifacts are authored. Nominated and evidenced rows are
    always listed; ordinary authored rows keep original order up to the cap.
    Routine experiment outputs stay reachable through their exact paths.
    """
    from . import candidate_nominations,research_memory
    nominated=set()
    for field in ('current_candidate','a_recommended','historical_a_recommendation','actual_submission'):
        value=summary.get(field)
        if isinstance(value,dict) and isinstance(value.get('candidate_id'),str):
            nominated.add(value['candidate_id'])
    nominations=candidate_nominations.table_project(summary)
    for row in [*nominations['representatives'],*nominations['extras']]:
        nominated.add(row['candidate'])
    selected=set()
    for name,row in rows.items():
        if name.startswith('search/candidate/') and row.get('observation',{}).get('id') in nominated:
            identity=(row.get('binding') or {}).get('implementation_id')
            if identity is not None:selected.add(identity)
    evidence=set()
    for kind in ('candidates','clues'):
        for row in research_memory.rows(retained_memory,kind):
            for item in row.get('evidence',[]):
                evidence.add(item['ref'])
    visible=[];omitted=[];authored=0
    for row in implementations:
        public=dict({key:row[key] for key in ('id','path','size_bytes')},
            label=row['label'].encode()[:80].decode('utf-8',errors='ignore'))
        if row['id'] in selected or f'inputs/history/{base}/'+row['path'] in evidence:
            visible.append(public)
        elif row['path'].startswith('artifacts/') and not row['path'].startswith('artifacts/experiments/'):
            (visible if authored<INDEX_IMPLEMENTATIONS else omitted).append(public)
            authored+=1
    return visible,omitted


def _implementation_pages(rows, node_label):
    """Keep each whole authored row reachable; size against the actual publication encoding."""
    remaining=[]
    pages=[]
    for row in rows:
        candidate=[*remaining,row]
        # Reserve the actual next link even for a page that may become the last.
        value=dict(version=VERSION,node=node_label,implementations=candidate,
            next_page=f'implementations-{len(pages)+2}.json')
        if remaining and (len(candidate)>INDEX_IMPLEMENTATIONS or
                len((json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode())>8192):
            pages.append(remaining)
            remaining=[]
        remaining.append(row)
    if remaining:pages.append(remaining)
    for number,items in enumerate(pages,1):
        page=dict(version=VERSION,node=node_label,implementations=items)
        if number<len(pages):page['next_page']=f'implementations-{number+1}.json'
        yield page


def prepare_node(root, job, payload, seal, *, inventory):
    """Prepare this node's mechanical publication before its acceptance marker."""
    from . import accepted_budget, accepted_search, contracts as c, originals,history,candidate_refs,lineage,budget
    root=Path(root)
    if inventory.base is None or inventory.policy is None or inventory.head is None:
        raise ValueError('Scientific publication requires its produced base, policy and head')
    state=inventory.head
    prefix=state['prefix']
    slot=state.get('current_job')
    if (not isinstance(slot,dict) or slot.get('step')!=job['step']
            or slot.get('status')!='terminal'
            or slot.get('job_ref')!=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json')):
        raise ValueError('Public publication requires its exact admitted scientific owner')
    _validate_publication_prefix(job,slot,prefix,review_binding=inventory.review_binding)
    origin=dict(goal_id=inventory.base['goal_id'],settings_ref=dict(state['settings_ref']))
    if prefix['branch']!=origin:
        raise ValueError('Scientific publication lost its local original identity')
    key=originals.identity_key(origin)
    base=f'nodes/{key}/{job["step"]:03d}'
    snapshot=root/'native-evidence'/f'{job["step"]:03d}'/'breadth-snapshot.json'
    prepared=root/PENDING
    if prepared.exists() or prepared.is_symlink():
        pending=c.read(c.regular(prepared))
        search_ref=pending['search_ref']
        staged=pending.get('prepared_seal')
        if isinstance(staged,dict):
            historical=dict(seal,breadth_snapshot=search_ref)
            for optional in (('raw_sha256',),('raw_sha256','candidate_reference_version','result_sha256')):
                candidate=dict(historical)
                for key in optional:candidate.pop(key,None)
                if staged==candidate:
                    # Finish the exact pre-digest or unmarked publication without
                    # upgrading its frozen identity. Every staged field matches.
                    for key in optional:seal.pop(key,None)
                    break
        _validate_prepared_owner(pending,head=state,seal=dict(seal,breadth_snapshot=search_ref))
        # Older PENDING values already bind the exact job, accepted prefix and
        # result above. Reuse their staged summary too; never resample completion
        # time or recompute an already prepared automatic-review charge.
        _write_once(snapshot,pending['search_delta']['summary'])
        if c.regular(snapshot).stat().st_size!=search_ref['size_bytes']:
            raise ValueError('Prepared scientific snapshot changed its declared size')
        seal['breadth_snapshot']=search_ref
        return pending
    if snapshot.exists() or snapshot.is_symlink():
        marker=snapshot.with_name('result-identity.json')
        if (marker.exists() or marker.is_symlink() or prefix['cutoff']>=job['step']
                or state['search_ref'].get('path')==snapshot.relative_to(root).as_posix()):
            raise ValueError('Cannot replace an accepted scientific snapshot')
        # Compatibility with interruption before older writers created PENDING:
        # only this exact terminal owner's unaccepted local snapshot is orphaned.
        c.regular(snapshot).unlink()
    prior=navigation(root,prefix)
    recent=([*prior.get('recent',[])] if prior else [])[-1:]
    item=dict(step=job['step'],role=job['role'],**lineage.authored_excerpt(payload),
        original=f'inputs/history/{base}/science.json')
    recent.append(item)
    observation=inventory.observation_document if seal.get('observations') else None
    if observation is not None and state.get('is_fork'):
        collisions = set()
        for value in observation['candidates']:
            raw = value['id']
            if candidate_refs.origin_candidate(origin, raw) == raw:
                continue
            alias = _key_file(root / MEMBERS / _view_key(prefix) / 'candidate-aliases', raw)
            if not alias.exists() and not alias.is_symlink():
                continue
            reserved=c.read(c.regular(alias))['candidate_id']
            if reserved!=raw:
                retained=accepted_budget.search_row(root,accepted_search.key('candidate',reserved),head=state)
                if (retained is None or retained.get('origin_identity')==origin
                        or retained['observation']['id']!=reserved
                        or candidate_refs.origin_candidate(retained['origin_identity'],raw)!=reserved):
                    raise ValueError('Candidate public alias lost its exact accepted original')
                collisions.add(raw)
        if collisions:
            source = originals.NodeSource(origin, job['step'], str(root), root)
            observation = candidate_refs.source_observation(
                source, job, observation, input_mapping={}, own_ids=collisions)
    budget_fraction=None
    completion_fraction=None
    supervision_facts=None
    automatic_review_cost=None
    basis=inventory.policy.get('supervision_budget_basis')
    if inventory.policy.get('supervision_policy') is not None and basis is not None:
        observed=accepted_budget.usage(root,head=state)
        limits=budget._snapshot(root,inventory.base,accepted_budget.AcceptedEvents(state))
        budget_fraction=budget.supervision_fraction(initial_tokens=basis['max_tokens'],
            initial_seconds=basis['max_seconds'],
            observed_tokens=observed.get('accounted_tokens',observed['observed_tokens']),
            active_seconds=limits['consumed_seconds'])
        supervision_facts=budget.supervision_budget_facts(basis,observed,limits)
        if (inventory.policy.get('supervision_policy') or {}).get('version')==4 and job['role']=='A':
            usage=state.current_job
            intent=inventory.native_intent or {}
            duration=(budget._advice_duration(intent,limits) if intent.get('budget_slice') is not None else None)
            automatic_review_cost=dict(tokens=usage['reported_tokens'],seconds=duration,
                job_ref=slot['job_ref'],task_ref=intent.get('task_ref'),step=job['step'],role=job['role'],
                complete=dict(tokens=usage['unknown_count']==0 and usage['complete'],
                    seconds=duration is not None and not limits.get('unmeasured_shutdown_tail')))
        # Reported lower bounds can prove a crossed trigger despite metering
        # gaps. They cannot establish consumption at A completion: filling an
        # old gap later must not masquerade as new post-review consumption.
        token_complete=(basis['max_tokens'] is None or
            observed.get('unknown_step_count')==0 and observed.get('blocking_unknown_count')==0
            and not observed.get('unknown_steps') and not observed.get('blocking_unknown_steps'))
        time_complete=(basis['max_seconds'] is None or
            limits['consumed_seconds'] is not None and not limits.get('unmeasured_shutdown_tail'))
        if token_complete and time_complete:
            completion_fraction=budget_fraction
    prior_research=prior['research'] if prior else {}
    note_publications=[];note_references={};note_public_refs={}
    for row in inventory.research_note_records:
        note_base=f'{base}/research-notes/{row["note_id"]}'
        published={kind:f'inputs/history/{note_base}/{name}'
            for kind,name in (('record','note.json'),('original','original.raw'))}
        note_public_refs[row['note_id']]=published
        for kind in ('record','original'):
            target=published[kind]
            note_references[row['public'][kind]]=target
            note_references[target]=target
            note_publications.append(dict(source=row['publication'][kind],
                path=target.removeprefix('inputs/history/')))
    effective_payload=payload
    memo_memory=None
    if job['role']=='W' and payload.get('research_memory') is None:
        from . import experiments, experiment_client
        from .protocol import stage_scope_for_job
        memo_dir=experiment_client._record_directory_from_facts(root,job['step'],job)
        memo_memory=experiments.compile_memo_memory(memo_dir,scope=stage_scope_for_job(root,job,task_ref=inventory.task_ref))
        if memo_memory is not None:
            effective_payload=dict(payload,research_memory=memo_memory)
    memory_facts=(_research_memory_facts(root,prefix,job,effective_payload,seal,observation,prior=prior_research,
        note_references=note_references)
        if job['role']=='W' and effective_payload.get('research_memory') is not None else None)
    retained_memory=lineage.retained_research_memory(prior_research,job,effective_payload,node_path=base,memory_facts=memory_facts,
        memo_page='memo-memory.json' if memo_memory is not None else None)
    final_review_frontier=None
    from . import delivery_review,supervision
    if (job['role']=='A' and delivery_review.scope(job)=='delivery_review'
            and payload.get('next_action')=='resume_research'
            and inventory.policy.get('search_policy') is not None
            and inventory.policy.get('supervision_policy') is not None):
        # The accepted job owns this exact input snapshot. Reconciliation may
        # have added receipts to the current head while A was assessing it;
        # only the originals frozen for this A have actually been presented.
        frozen=c.read(originals.resolve_root_ref(root,job['history']['breadth_snapshot']))
        final_review_frontier=supervision.request(frozen,final=True)
    search_delta=accepted_search.prepare_node_from_facts(root,job,payload,seal,summary=state['search'],
        lookup=lambda name:accepted_budget.search_row(root,name,head=state),
        usage_lookup=lambda number:accepted_budget.native_usage_row(root,number,head=state),
        observation=observation,delivery_facts=inventory.delivery,policy=inventory.policy,origin=origin,
        budget_fraction=budget_fraction,completion_fraction=completion_fraction,
        budget_facts=supervision_facts,automatic_review_cost=automatic_review_cost,
        inherited_supervision_admission=inventory.inherited_supervision_admission,
        final_review_frontier=final_review_frontier,
        question_changed=_authored_question_changed(prior_research,retained_memory),
        job_ref=slot['job_ref'])
    aliases={};implementation_candidates={}
    if observation is not None:
        references=candidate_refs.references([dict(step=job['step'],role=job['role'],observation=observation)])
        for value in observation['candidates']:
            candidate_key=accepted_search.key('candidate',value['id'])
            row=search_delta['rows'].get(candidate_key)
            if row is None:continue
            public=references.get(value['id'],value['id'])
            public=row.setdefault('public_reference',public)
            row.setdefault('origin_identity',origin)
            binding=_material_binding(root,job,seal,observation,value)
            if binding is not None:
                row.setdefault('binding',binding)
                identity=binding['implementation_id']
                if row['first_step']==job['step']:
                    if identity not in implementation_candidates:
                        saved=_key_file(root/MEMBERS/_view_key(prefix)/'implementation-candidates',identity)
                        implementation_candidates[identity]=(c.read(c.regular(saved)) if saved.exists() else dict(count=0,candidate_id=None))
                    item=implementation_candidates[identity]
                    item['count']+=1
                    item['candidate_id']=value['id'] if item['count']==1 else None
            aliases[public]=value['id']
    implementations=[]
    for index,row in enumerate(sorted(seal['materials'],key=lambda row:row['path']),1):
        path=_material_nav_path(job['step'],row['path'])
        if path is None:raise ValueError('Sealed managed material path is malformed')
        implementations.append(dict(id=f'{job["role"]}{job["step"]:03d}-I{index:03d}',
            label=Path(row['path']).name,path=path,size_bytes=row['size_bytes']))
    node=dict(version=VERSION,step=job['step'],role=job['role'],science='science.json',scientific_original='scientific-original.json',
        recent=recent,node_count=prefix['count']+1,
        previous=prefix['tip']['navigation']['path'] if prefix['tip'] is not None else None,
        implementations=implementations,
        scope='Accepted authored science and exact implementation locators; no inherited qualification.')
    if note_publications:
        node['research_note_files']=[dict(path=row['path'].removeprefix(base+'/'),
            size_bytes=row['source']['size_bytes']) for row in note_publications]
    from . import execution_facts
    fact_scope=dict(kind='accepted_sources',node=f'{job["role"]}{job["step"]:03d}')
    try:
        node['execution_facts']=execution_facts.combine(
            previous=prior.get('execution_facts') if prior is not None else None,
            current=inventory.execution_fact_view,scope=fact_scope,
            source_cutoff=max(prefix['cutoff'],job['step']),node_count=prefix['count']+1,
            navigation=[f'inputs/history/{base}/execution-facts.json'])
    except (KeyError,TypeError,ValueError,OverflowError):
        node['execution_facts']=execution_facts.unavailable(scope=fact_scope)
    from . import research_notes
    try:
        current_notes=research_notes.render(inventory.research_note_records,
            scope=fact_scope,public_refs=note_public_refs,unavailable_notes=inventory.research_note_diagnostics)
    except (KeyError,TypeError,ValueError,OverflowError):
        count=len(inventory.research_note_records)+len(inventory.research_note_diagnostics)
        current_notes=dict(version=1,scope=fact_scope,note_count=count,omitted_rows=count,
            notes=[],navigation=[],coverage='partial',
            unavailable_notes=[dict(note_id=None,diagnostic='research_note_preview_unavailable')])
    try:
        node['research_notes']=research_notes.combine(
            previous=prior.get('research_notes') if prior is not None else None,
            current=current_notes,scope=fact_scope,
            source_cutoff=max(prefix['cutoff'],job['step']),node_count=prefix['count']+1,
            navigation=[f'inputs/history/{base}/research-notes.json'])
        if note_publications:
            node['research_notes']['directory']=dict(kind='directory',
                path=f'inputs/history/{base}/research-notes',
                layout='<note-id>/note.json and <note-id>/original.raw',
                read_hint='List this one directory for omitted note IDs, then read their originals.',
                scope='Exact authored notes published by this accepted node.')
            node['research_notes']=research_notes.fit_view(node['research_notes'])
    except (KeyError,TypeError,ValueError,OverflowError):
        # An optional preview failure does not change accepted science.
        node['research_notes']=None
    node['research']=lineage.research_navigation(prior_research,job,payload,node_path=base,
        retained_memory=retained_memory)
    node['entities']=[]
    for name,row in search_delta['rows'].items():
        parts=name.split('/',2)
        if len(parts)!=3 or parts[1] not in {'mechanism','candidate','work'}:continue
        public=row.get('public_reference',parts[2])
        page=_key_file(Path('entities')/parts[1],public).as_posix()
        node['entities'].append(dict(kind=parts[1],reference=public,page='inputs/history/'+page))
    from . import research_memory
    research=research_memory.compact_navigation(node['research'])
    navigation_facts={field:node.pop(field) for field in
        ('recent','implementations','research_note_files') if field in node}
    navigation_views={field:node.pop(field) for field in ('execution_facts','research_notes')}
    if memo_memory is not None:
        navigation_views['memo_memory']=dict(research_memory=memo_memory)
    for field,value in navigation_views.items():
        if value is not None:node[field]=field.replace('_','-')+'.json'
    if note_publications:node['research_note_directory']='research-notes'
    node['research']='research.json'
    node['implementation_count']=len(implementations)
    node['implementations'],omitted=_key_implementations(implementations,rows=search_delta['rows'],
        summary=search_delta['summary'],retained_memory=retained_memory,base=base)
    if omitted:
        node['implementations_omitted_count']=len(omitted)
        node['implementations_next_page']=IMPLEMENTATION_PAGE
        pages=list(_implementation_pages(omitted,f'{job["role"]}{job["step"]:03d}'))
        navigation_views['implementations_next_page']=pages[0]
        if len(pages)>1:
            node['implementation_page_count']=len(pages)
            navigation_views.update({f'implementations-{n}.json':page for n,page in enumerate(pages[1:],2)})
    node['scope']='Accepted navigation; read original science for conclusions and limitations.'
    nav_ref=dict(path=base+'/index.json')
    # Size is the normal JSON publication size, not a new digest or authority.
    nav_ref['size_bytes']=len((json.dumps(node,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode())
    tip=dict(origin_identity=origin,step=job['step'],
        seal_ref=dict(path=str(root/'native-evidence'/f'{job["step"]:03d}'/'result-identity.json')),navigation=nav_ref)
    updated=dict(prefix,tip=tip,cutoff=max(prefix['cutoff'],job['step']),count=prefix['count']+1)
    membership=dict(branch=prefix['branch'],origin_identity=origin,step=job['step'],
        ordinal=updated['count'],original_root=str(root),storage_root=str(root),
        seal_ref=tip['seal_ref'],navigation=nav_ref,navigation_facts=navigation_facts,
        research_ref=dict(path='research.json',size_bytes=len(research_memory.publication_bytes(research))))
    for field,value in navigation_views.items():
        if value is not None:
            reference=dict(path=node.get(field,field),size_bytes=len((json.dumps(
                value,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()))
            if field in node:membership[field+'_ref']=reference
            else:membership.setdefault('implementation_page_refs',[]).append(reference)
    snapshot_size=len((json.dumps(search_delta['summary'],ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode())
    snapshot_ref=dict(origin_identity=origin,path=snapshot.relative_to(root).as_posix(),size_bytes=snapshot_size)
    seal['breadth_snapshot']=snapshot_ref
    pending=dict(version=VERSION,step=job['step'],job_ref=c.record_ref(root/'jobs'/f'{job["step"]:03d}.json'),
        previous=prefix,prefix=updated,node=node,member=membership,search_delta=search_delta,
        result_ref=seal['result_ref'],search_ref=snapshot_ref,
        terminal_job=slot,previous_search_ref=state['search_ref'],prepared_seal=dict(seal),
        candidate_aliases=aliases,implementation_candidates=implementation_candidates,
        research=research,research_encoding='compact-v1',navigation_views=navigation_views,
        research_note_publications=note_publications,
        implementation_publications=[dict(source=row['source'],path=f'{base}/'+public['path'],
            size_bytes=row['size_bytes']) for row,public in zip(
                sorted(seal['materials'],key=lambda row:row['path']),implementations)])
    # PENDING freezes completion facts before the first snapshot publication.
    # A retry materializes this same delta rather than sampling live time again.
    c.write(root/PENDING,pending)
    _write_once(snapshot,search_delta['summary'])
    return pending


def commit_node(root, pending):
    """Independent entry: observe the current owner before committing recovery."""
    from . import accepted_budget, contracts as c
    state=accepted_budget.read(root)
    marker=c.regular(Path(root)/'native-evidence'/f'{pending["step"]:03d}'/'result-identity.json')
    seal=c.read(marker)
    return commit_node_from_facts(root,pending,base=state.base,head=state,seal=seal)


def commit_node_from_facts(root, pending, *, base, head, seal):
    """Admit and publish the prepared delta under the same fresh ledger writer."""
    from . import contracts as c, accepted_budget, budget
    if base is None or head is None or seal is None:
        raise ValueError('Scientific publication requires its produced base, head and seal')
    root=Path(root);step=pending['step'];state=head
    slot=state.get('current_job')
    if (state['prefix'] not in (pending['previous'],pending['prefix'])
            or not isinstance(slot,dict) or slot.get('step')!=step
            or slot.get('job_ref')!=pending['job_ref']):
        raise ValueError('Accepted public publication lost its active view owner')
    with budget._ledger_writer_from_base(root,base=base):
        state=accepted_budget.recover(root,accepted_budget.load(root,base=base))
        prefix=pending['prefix'];member_value=pending['member']
        accepted_budget._validate_scientific_publication_owner(state,step,
            previous_prefix=pending['previous'],prefix=prefix,job_ref=pending['job_ref'])
        job=accepted_budget._scientific_publication_job(state,step,job=state.current_job,job_ref=pending['job_ref'],
            role=pending['node']['role'],result_ref=pending['result_ref'],search_ref=pending['search_ref'])
        _validate_prepared_owner(pending,head=state,seal=seal)
        c.regular(root/'native-evidence'/f'{step:03d}'/'result-identity.json')
        directory=visibility(root,prefix)/Path(prefix['tip']['navigation']['path']).parent
        directory.mkdir(parents=True,exist_ok=True)
        result=c.regular(Path(seal['result_ref']['path']))
        result.chmod(0o400)
        science=directory/'science.json'
        if science.exists():
            if not science.samefile(result):raise ValueError('Accepted public science alias changed')
        else:os.link(result,science,follow_symlinks=False)
        original=c.regular(Path(seal['raw_ref']['path']))
        raw_alias=directory/'scientific-original.json'
        if raw_alias.exists():
            if not raw_alias.samefile(original):raise ValueError('Accepted public scientific original changed')
        else:os.link(original,raw_alias,follow_symlinks=False)
        for row in pending.get('research_note_publications',[]):
            source=c.regular(Path(row['source']['path']))
            from . import experiments
            actual=experiments.proof(source)
            if any(actual.get(key)!=value for key,value in row['source'].items()):
                raise ValueError('Accepted authored note original changed')
            target=visibility(root,prefix)/row['path']
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():
                if not target.samefile(source):raise ValueError('Accepted authored note alias changed')
            else:os.link(source,target,follow_symlinks=False)
        for row in pending.get('implementation_publications',[]):
            source=c.regular(root/row['source'])
            if source.stat().st_size!=row['size_bytes']:
                raise ValueError('Accepted implementation original changed')
            target=visibility(root,prefix)/row['path']
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():
                if not target.samefile(source):raise ValueError('Accepted implementation alias changed')
            else:os.link(source,target,follow_symlinks=False)
        _write_once(directory/'index.json',pending['node'])
        # Older prepared publications retain the complete inline node.
        _write_research_once(directory/'research.json',pending.get('research',pending['node']['research']),
            encoding=pending.get('research_encoding'))
        for field,reference in navigation_files(pending['node'],member_value).items():
            _write_once(directory/reference['path'],pending['navigation_views'][field])
        for public,canonical in pending['candidate_aliases'].items():
            from . import accepted_search
            row=pending['search_delta']['rows'][accepted_search.key('candidate',canonical)]
            _publish_candidate_alias(root,prefix,public,canonical,first_step=row['first_step'])
        for identity,value in pending['implementation_candidates'].items():
            c.write(_key_file(root/MEMBERS/_view_key(prefix)/'implementation-candidates',identity),value)
        for key,row in pending['search_delta']['rows'].items():
            parts=key.split('/',2)
            if len(parts)!=3 or parts[1] not in {'candidate','work'}:continue
            public=(row.get('public_reference') if parts[1]=='candidate' else None) or parts[2]
            value=_public_entity(parts[1],row)
            c.write(_key_file(visibility(root,prefix)/'entities'/parts[1],public),value)
        references={row['observation']['id']:row['public_reference']
            for name,row in pending['search_delta']['rows'].items()
            if name.startswith('search/candidate/') and row.get('public_reference') is not None}
        _publish_breadth(visibility(root,prefix),pending['search_delta']['summary'],
            branch=prefix['branch'],candidate_references=references)
        committed=accepted_budget._publish_scientific_seal(root,step,state,job=job,prefix=prefix,
            result_ref=seal['result_ref'],search_delta=pending['search_delta'],search_ref=pending['search_ref'])
        accepted=committed.current_job
        member_value=dict(member_value,scientific_event=accepted['output_event_ref'])
        _write_once(_member_path(root,prefix,member_value['origin_identity'],step),member_value)
        _write_once(root/MEMBERS/_view_key(prefix)/'logical'/f'{step:03d}.json',dict(origin_identity=member_value['origin_identity']))
        _write_once(root/MEMBERS/_view_key(prefix)/'ordinals'/f'{member_value["ordinal"]:09d}.json',
            dict(origin_identity=member_value['origin_identity'],step=step))
        from . import history
        history.refresh_from_state(root,step+1,state=committed)
        (root/PENDING).unlink(missing_ok=True)
        return prefix


def settle_pending(root, *, head):
    """Complete retained science before a same-call recovery changes its cut."""
    from . import contracts as c
    path=Path(root)/PENDING
    if not path.exists() and not path.is_symlink():return False
    c.regular(path)
    slot=head.get('current_job')
    if not isinstance(slot,dict) or slot.get('status') not in {'terminal','sealed'}:
        raise ValueError('Prepared scientific publication lost its current terminal owner')
    # This never launches a native task. The existing seal owner accepts the
    # exact retained terminal original, or reconciles its already written marker.
    c.seal_result(Path(root),slot['step'])
    return True


def reconcile(root):
    """A crash can leave one prepared current node, never an undiscovered prefix."""
    from . import contracts as c
    path=Path(root)/PENDING
    if not path.exists():return
    value=c.read(c.regular(path))
    marker=Path(root)/'native-evidence'/f'{value["step"]:03d}'/'result-identity.json'
    if marker.exists():commit_node(root,value)


def input_rows(job):
    return job.get('history',{}).get('inputs',[])


def _authored_question_changed(prior, retained_memory):
    """Compare one validated retained memory with its prior complete owner value."""
    question=(retained_memory or {}).get('question')
    if not isinstance(question,str) or not question.strip():return None
    previous=((prior or {}).get('candidate_memory') or {}).get('question')
    return question!=previous
