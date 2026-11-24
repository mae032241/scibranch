"""Accepted-prefix handoff boundaries, without a native or executor process."""
import json
from pathlib import Path

import pytest

from scidiscovery.research_loop import accepted_budget,accepted_prefix,contracts as c,controller,native
from scidiscovery.research_loop import worker_execution_bridge,experiments
from scidiscovery.research_loop import fork_service,fork_runtime,originals


@pytest.fixture
def instance(tmp_path):
    public=tmp_path/'public';public.mkdir()
    objective=public/'goal.md';objective.write_text('Retain exact original synthetic findings.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['fixture-never-launch'],max_tokens=100000,
        max_seconds=600,max_steps=40,model='fixture',reasoning_effort='high',search_policy=None)
    return root


def seal(root,step,*,parents=(),selection=None,extra_artifacts=0):
    job=c.build_job(root,step,'E',list(parents))
    record=root/'native-evidence'/f'{step:03d}'
    intent=dict(step=step,task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,step,record,intent)
    work=c.workspace(root,step)
    (work/'artifacts/subject.txt').write_text(f'Original {step}.\n')
    for index in range(extra_artifacts):
        (work/f'artifacts/extra-{index:04d}.txt').write_text(f'Exact artifact {index}.\n')
    c.write(record/'science-output.json',dict(summary='A retained contribution',
        scientific_result='Synthetic finding; no scientific effectiveness asserted.',
        limitations=['No model or solver was run.'],implementation_selection=selection))
    c.write(record/'usage.json',dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,native_started=False,
        usage=native.usage(root),raw_ref=c.file_ref(record/'science-output.json')))
    c.seal_result(root,step)
    return job,record


def test_prefix_is_thin_and_public_navigation_reuses_one_accepted_science_body(instance):
    for step in range(1,5):seal(instance,step,parents=[step-1] if step>1 else [])
    job=c.build_job(instance,5,'E',[4])
    assert 'nodes' not in job['history'] and 'files' not in job['history']
    prefix=accepted_prefix.for_job(job)
    assert prefix['count']==4 and prefix['cutoff']==4
    node=accepted_prefix.navigation(instance,prefix)
    assert [row['step'] for row in node['recent']]==[3,4]
    public=accepted_prefix.visibility(instance,prefix)
    science=public/prefix['tip']['navigation']['path']
    assert (science.parent/'science.json').samefile(instance/'native-evidence/004/result.json')
    assert str(instance) not in json.dumps(node)


def test_public_index_stays_small_with_complete_private_exact_inventory(instance):
    seal(instance,1,extra_artifacts=256)
    prefix=accepted_budget.read(instance)['prefix']
    accepted=accepted_prefix.member(instance,prefix,1)
    public=accepted_prefix.visibility(instance,prefix)
    path=public/accepted['navigation']['path']
    raw=path.read_bytes()
    index=json.loads(raw)
    assert len(raw)<8192
    assert index['research']=='research.json'
    assert index['implementation_count']==257
    # E authors artifacts/ like every role: 32 first-screen rows, then bounded pages.
    assert [row['id'] for row in index['implementations']]==[f'E001-I{number:03d}' for number in range(1,33)]
    assert index['implementations_omitted_count']==225
    assert index['implementations_next_page']=='implementations.json'
    assert not {'recent','research_note_files','navigation_facts'} & index.keys()
    assert index['execution_facts']=='execution-facts.json'
    assert index['research_notes']=='research-notes.json'
    complete=accepted['navigation_facts']['implementations']
    assert len(complete)==257
    assert [row['id'] for row in complete]==[f'E001-I{number:03d}' for number in range(1,258)]
    for row in complete:
        artifact=path.parent/row['path']
        assert artifact.stat().st_size==row['size_bytes']
        assert artifact.samefile(instance/'project/nodes/001'/row['path'])
    page_ref=accepted['implementations_next_page_ref']
    page=path.parent/page_ref['path']
    assert page_ref['path']=='implementations.json' and page.stat().st_size==page_ref['size_bytes']
    assert not page.stat().st_mode&0o222
    overflow=[]
    refs=[page_ref,*accepted['implementation_page_refs']]
    for i,ref in enumerate(refs):
        raw=(page.parent/ref['path']).read_bytes()
        assert len(raw)==ref['size_bytes']<=8192
        data=json.loads(raw)
        assert len(data['implementations'])<=32
        assert data.get('next_page')==(refs[i+1]['path'] if i+1<len(refs) else None)
        overflow.extend(data['implementations'])
    assert overflow==[dict({key:row[key] for key in ('id','path','size_bytes')},label=row['label'])
        for row in complete[32:]]
    assert overflow[0]['id']=='E001-I033'
    assert (path.parent/overflow[0]['path']).samefile(instance/'project/nodes/001'/overflow[0]['path'])
    assert 'implementations_next_page' not in accepted['navigation_facts']
    hydrated=accepted_prefix.navigation(instance,prefix)
    # The public page never replaces the complete private host inventory.
    assert hydrated['implementations']==complete
    assert hydrated['implementations_next_page']=='implementations.json'
    assert hydrated['recent'][0]['step']==1
    for field in ('execution_facts','research_notes'):
        reference=accepted[field+'_ref']
        sidecar=path.parent/reference['path']
        assert sidecar.stat().st_size==reference['size_bytes']<=4096
        assert hydrated[field]==c.read(sidecar)
        assert hydrated[field]['navigation']==['inputs/history/'+str(Path(accepted['navigation']['path']).parent/reference['path'])]
        assert field not in accepted['navigation_facts']
    from scidiscovery.research_loop import research_memory
    assert hydrated['research']==research_memory.expand_navigation(c.read(path.parent/'research.json'))
    assert (path.parent/'research.json').stat().st_size==accepted['research_ref']['size_bytes']


def test_navigation_keeps_authored_worker_artifacts_without_routine_experiment_logs(instance):
    artifacts=[dict(id='W001-I001',label='analysis.py',path='artifacts/analysis.py',size_bytes=12),
        dict(id='W001-I002',label='stdout.log',
            path='artifacts/experiments/call-1/artifacts/stdout.log',size_bytes=9000),
        dict(id='W001-I003',label='attachment.txt',path='artifacts/attachment.txt',size_bytes=8)]
    visible,omitted=accepted_prefix._key_implementations(artifacts,rows={},
        summary=accepted_budget.read(instance)['search'],retained_memory=None,base='nodes/source/001')
    assert visible==[artifacts[0],artifacts[2]] and omitted==[]


def test_evidenced_rows_are_listed_outside_the_authored_first_screen_cap(instance):
    authored=[dict(id=f'A001-I{index:03d}',label=f'note-{index:03d}.md',
        path=f'artifacts/note-{index:03d}.md',size_bytes=index) for index in range(1,41)]
    log=dict(id='A001-I041',label='stdout.log',path='artifacts/experiments/call-1/artifacts/stdout.log',size_bytes=7)
    memory=dict(clues=[dict(evidence=[dict(ref='inputs/history/nodes/source/001/'+log['path']),
        dict(ref='inputs/history/nodes/source/001/'+authored[39]['path'])])])
    visible,omitted=accepted_prefix._key_implementations([*authored,log],rows={},
        summary=accepted_budget.read(instance)['search'],retained_memory=memory,base='nodes/source/001')
    assert visible==[*authored[:32],authored[39],log]
    assert omitted==authored[32:39]


@pytest.mark.parametrize('damage',['missing','size_changed'])
@pytest.mark.parametrize('filename',['research.json','execution-facts.json','research-notes.json'])
def test_external_navigation_sidecar_is_exact_in_navigation_and_fork_closure(instance,tmp_path,damage,filename):
    seal(instance,1)
    c.build_job(instance,2,'E',[1])
    prefix=accepted_budget.read(instance)['prefix']
    path=accepted_prefix.visibility(instance,prefix)/Path(prefix['tip']['navigation']['path']).parent/filename
    if damage=='missing':path.unlink()
    else:
        path.chmod(0o600)
        with path.open('ab') as stream:stream.write(b'\n')
    with pytest.raises((OSError,ValueError)):
        accepted_prefix.navigation(instance,prefix)
    from scidiscovery.research_loop import fork_sources
    with pytest.raises((OSError,ValueError)):
        fork_sources.inspect_source(instance,2)


@pytest.mark.parametrize('damage',['missing','size_changed'])
def test_fork_rejects_damaged_last_implementation_page(instance, damage):
    from scidiscovery.research_loop import fork_sources
    seal(instance,1,extra_artifacts=78)
    c.build_job(instance,2,'E',[1])
    prefix=accepted_budget.read(instance)['prefix']
    member=accepted_prefix.member(instance,prefix,1)
    directory=accepted_prefix.visibility(instance,prefix)/Path(member['navigation']['path']).parent
    path=directory/member['implementation_page_refs'][-1]['path']
    if damage=='missing':path.unlink()
    else:
        path.chmod(0o600)
        with path.open('ab') as stream:stream.write(b'\n')
    with pytest.raises((OSError,ValueError)):fork_sources.inspect_source(instance,2)


def test_long_authored_paths_limit_page_bytes_before_the_row_limit():
    rows=[dict(id=f'W001-I{i:03d}',path='artifacts/'+('測試/'*160)+str(i),size_bytes=1)
        for i in range(1,49)]
    pages=list(accepted_prefix._implementation_pages(rows,'W001'))
    assert all(len(page['implementations'])<32 and
        len((json.dumps(page,ensure_ascii=False,indent=2)+'\n').encode())<=8192 for page in pages)
    assert [row for page in pages for row in page['implementations']]==rows


@pytest.mark.parametrize('stored_format',['inline','private_previews'])
def test_fork_preserves_immutable_historical_navigation_formats(instance,tmp_path,monkeypatch,stored_format):
    prepare=accepted_prefix.prepare_node
    def historical_publication(*args,**kwargs):
        pending=prepare(*args,**kwargs)
        if 'navigation_views' not in pending:return pending
        node=pending['node'];member=pending['member']
        previews=pending.pop('navigation_views')
        for field,value in previews.items():
            node.pop(field,None);member.pop(field+'_ref',None)
            member['navigation_facts'][field]=value
        if stored_format=='inline':
            node.update(member.pop('navigation_facts'))
            node['research']=pending['research']
            member.pop('research_ref')
        member['navigation']['size_bytes']=len((json.dumps(
            node,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode())
        c.write(Path(args[0])/accepted_prefix.PENDING,pending)
        return pending
    with monkeypatch.context() as patch:
        patch.setattr(accepted_prefix,'prepare_node',historical_publication)
        seal(instance,1)
    c.build_job(instance,2,'E',[1])
    prefix=accepted_budget.read(instance)['prefix']
    member=accepted_prefix.member(instance,prefix,1)
    public=accepted_prefix.visibility(instance,prefix)
    index=public/member['navigation']['path']
    original=index.read_bytes()
    expected=accepted_prefix.navigation(instance,prefix)
    with controller._writer(instance):pass
    child=tmp_path/'historical-fork'
    limits=dict(max_tokens=10000,max_seconds=60,max_steps=8)
    preview=fork_service.preview(instance,2,child,budget=limits)
    assert preview['status']=='fork_preview_ready',preview
    created=fork_service.create(instance,2,child,budget=limits,
        expected_preview_id=preview['preview_id'],operation_id='historical-'+stored_format)
    assert created['state']=='paused',created
    inherited=accepted_budget.read(child)['prefix']
    assert (accepted_prefix.visibility(child,inherited)/member['navigation']['path']).read_bytes()==original
    assert index.read_bytes()==original
    actual=accepted_prefix.navigation(child,inherited)
    for field in ('research','execution_facts','research_notes','implementations'):
        assert actual[field]==expected[field]
    assert accepted_prefix.navigation_files(c.read(index),member)=={}


def test_exact_old_implementation_remains_selectable_without_full_history_arrays(instance):
    for step in range(1,9):seal(instance,step,parents=[step-1] if step>1 else [])
    original=instance/'project/nodes/001/artifacts/subject.txt'
    identity=original.stat()
    seal(instance,9,parents=[8],selection=['E001-I001'])
    job=c.build_job(instance,10,'E',[9])
    chosen=job['selected_inputs'][0]
    assert chosen['label']=='E001-I001' and chosen['origin_step']==1
    assert chosen['material']['source']==str(original)
    current=original.stat()
    assert (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)==(
        identity.st_dev,identity.st_ino,identity.st_size,identity.st_mtime_ns)
    assert 'nodes' not in job['history'] and 'files' not in job['history']


def test_old_prefix_cannot_accept_a_later_member_by_merely_raising_its_cutoff(instance):
    seal(instance,1)
    old=accepted_budget.read(instance)['prefix']
    seal(instance,2,parents=[1])
    with pytest.raises(ValueError,match='outside its accepted branch prefix'):
        accepted_prefix.member(instance,dict(old,cutoff=2),2)
    other=dict(old,visibility_root=dict(path='host-history/accepted-public/other-branch'))
    accepted_prefix.visibility(instance,old).parent.joinpath('other-branch').mkdir()
    with pytest.raises(FileNotFoundError):accepted_prefix.member(instance,other,1)


@pytest.mark.parametrize('choice',['','h001 m1','h001\nm1','h001\x7fm1'])
def test_public_execution_bridge_refuses_malformed_mechanism_choices(tmp_path,choice):
    with pytest.raises(experiments.CallerError,match='exact existing mechanism_ref'):
        worker_execution_bridge._arguments(['run','--mechanism',choice],tmp_path)


@pytest.mark.parametrize('choice',['17','h001.m1','0','01'])
def test_public_execution_bridge_preserves_mechanism_for_protocol_owner_validation(tmp_path,choice):
    # Transport accepts exact references used by Worker research v3 and leaves
    # legacy ordinal/canonical-number validation to the experiment owner.
    assert worker_execution_bridge._arguments(['run','--mechanism',choice],tmp_path)==['run','--mechanism',choice]


def test_fork_uses_selected_task_input_snapshot_and_freezes_public_members(instance,tmp_path):
    for step in range(1,5):seal(instance,step,parents=[step-1] if step>1 else [])
    selected=c.read(instance/'jobs/003.json')
    input_ref=selected['history']['breadth_snapshot']
    before=c.read(originals.resolve_root_ref(instance,input_ref))
    assert before['node_count']==2
    with controller._writer(instance):pass
    child=tmp_path/'fork'
    limits=dict(max_tokens=10000,max_seconds=60,max_steps=8)
    preview=fork_service.preview(instance,3,child,budget=limits)
    assert preview['status']=='fork_preview_ready',preview
    created=fork_service.create(instance,3,child,budget=limits,
        expected_preview_id=preview['preview_id'],operation_id='snapshot-input-cut')
    assert created['state']=='paused',created
    head=accepted_budget.read(child)
    assert head['search']['node_count']==2
    assert head['search']['table']==before['table']
    assert head['prefix']['count']==2
    assert head['prefix']['branch']['goal_id']!=selected['history']['prefix']['branch']['goal_id']
    with pytest.raises(FileNotFoundError):accepted_prefix.member(child,head['prefix'],3)
    public=accepted_prefix.visibility(child,head['prefix'])
    nav=accepted_prefix.navigation(child,head['prefix'],2)
    member=accepted_prefix.member(child,head['prefix'],2)
    parent_prefix=selected['history']['prefix']
    parent_public=accepted_prefix.visibility(instance,parent_prefix)
    assert (public/member['navigation']['path']).read_bytes()==(
        parent_public/member['navigation']['path']).read_bytes()
    assert (public/Path(member['navigation']['path']).parent/'research.json').samefile(
        parent_public/Path(member['navigation']['path']).parent/'research.json')
    for field in ('execution_facts','research_notes'):
        reference=member[field+'_ref']
        relative=Path(member['navigation']['path']).parent/reference['path']
        assert (public/relative).samefile(parent_public/relative)
        assert nav[field]==c.read(public/relative)
    assert len(member['navigation_facts']['implementations'])==1
    manifest=originals._manifest(child)
    research_path=parent_prefix['visibility_root']['path']+'/'+str(Path(member['navigation']['path']).parent/'research.json')
    retained=next(row for row in manifest['entries'] if row['path']==research_path)
    assert retained['visibility']=='historical_science'
    assert retained['size_bytes']==member['research_ref']['size_bytes']
    for reference in accepted_prefix.navigation_files(c.read(public/member['navigation']['path']),member).values():
        relative=Path(member['navigation']['path']).parent/reference['path']
        retained=next(row for row in manifest['entries']
            if row['path']==parent_prefix['visibility_root']['path']+'/'+relative.as_posix())
        assert retained['visibility']=='historical_science'
        assert retained['size_bytes']==reference['size_bytes']
    assert (public/member['navigation']['path']).parent.joinpath('scientific-original.json').samefile(
        instance/'native-evidence/002/science-output.json')
    assert nav['step']==2
    rebuilt=fork_runtime.build_selected_job(child,3)
    assert rebuilt['history']['prefix']==head['prefix']
    assert rebuilt['history']['breadth_snapshot']==head['search_ref']


def test_fork_hardlinks_the_exact_authored_overflow_page(instance,tmp_path):
    seal(instance,1,extra_artifacts=75)
    seal(instance,2,parents=[1],selection=['E001-I076'])
    seal(instance,3,parents=[2])
    parent_prefix=accepted_budget.read(instance)['prefix']
    member=accepted_prefix.member(instance,parent_prefix,1)
    reference=member['implementations_next_page_ref']
    relative=Path(member['navigation']['path']).parent/reference['path']
    parent_page=accepted_prefix.visibility(instance,parent_prefix)/relative
    with controller._writer(instance):pass
    child=tmp_path/'fork'
    limits=dict(max_tokens=10000,max_seconds=60,max_steps=8)
    preview=fork_service.preview(instance,3,child,budget=limits)
    assert preview['status']=='fork_preview_ready',preview
    created=fork_service.create(instance,3,child,budget=limits,
        expected_preview_id=preview['preview_id'],operation_id='overflow-page')
    assert created['state']=='paused',created
    head=accepted_budget.read(child)['prefix']
    child_page=accepted_prefix.visibility(child,head)/relative
    assert child_page.samefile(parent_page) and child_page.stat().st_size==reference['size_bytes']
    assert c.read(child_page)['implementations'][0]['id']=='E001-I033'
    inherited=accepted_prefix.member(child,head,1)
    assert inherited['implementations_next_page_ref']==reference
    for ref in member['implementation_page_refs']:
        extra=relative.parent/ref['path']
        assert (accepted_prefix.visibility(child,head)/extra).samefile(
            accepted_prefix.visibility(instance,parent_prefix)/extra)
    last=c.read(child_page.parent/member['implementation_page_refs'][-1]['path'])['implementations'][-1]
    assert last['id']=='E001-I076' and (child_page.parent/last['path']).is_file()
    rebuilt=fork_runtime.build_selected_job(child,3)
    assert rebuilt['selected_inputs'][0]['label']==last['id']
    retained=next(row for row in originals._manifest(child)['entries']
        if row['path']==parent_prefix['visibility_root']['path']+'/'+relative.as_posix())
    assert retained['visibility']=='historical_science' and retained['size_bytes']==reference['size_bytes']
    assert accepted_prefix.navigation(child,head,1)['implementations']==member['navigation_facts']['implementations']


def test_cold_controller_without_disposable_route_starts_at_the_current_accepted_job(instance,monkeypatch):
    from scidiscovery.research_loop import handoff_state
    # No direct predecessor input: an old seal is irrelevant to this routing check.
    for step in range(1,9):seal(instance,step)
    (instance/'host-history/controller-route.json').unlink(missing_ok=True)
    read=c.read
    class RoutedCurrent(Exception):pass
    def observed(path):
        path=Path(path)
        if path.parent==instance/'jobs':
            assert int(path.stem)==8,'Cold controller reopened an old scientific job'
        if path.name in {'result-identity.json','result.json','science-output.json'} and path.is_relative_to(instance/'native-evidence'):
            assert path.parent.name=='008','Cold controller reopened old scientific facts'
        return read(path)
    def routed(root,step,role,result,job,current_h,current_w):
        assert step==8 and role=='E' and job['step']==8
        raise RoutedCurrent
    monkeypatch.setattr(c,'read',observed)
    monkeypatch.setattr(controller,'_route',routed)
    assert handoff_state.current(instance) is None
    with controller._writer(instance),pytest.raises(RoutedCurrent):
        controller._run(instance)
