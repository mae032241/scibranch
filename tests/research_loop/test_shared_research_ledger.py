"""Shared research navigation reuses accepted originals without grading science."""
import json

import pytest

from scidiscovery.research_loop import accepted_prefix, contracts as c, history, lineage, research_memory, shared_input_views
from test_history_handoff import finish
from test_lineage_view import scene


def test_authored_research_navigation_separates_consultation_and_assessment():
    prior={}
    private_value='host-private-sentinel-do-not-publish'
    for step,role,purpose in [(1,'H',None),(2,'W',None),(3,'A',None),(4,'A','worker_consultation')]:
        prior=lineage.research_navigation(prior,dict(step=step,role=role,purpose=purpose,
                budget=dict(tokens=private_value),cursor=private_value,private_path='/tmp/'+private_value),
            dict(summary='作者原文'*200,scientific_result='Unresolved question: source evidence is missing.',
                limitations=['局限'*200,'Original missing input','Third limitation'],next_action='wait'),
            node_path=f'nodes/original/{step:03d}')
    assert prior['latest_h']['source_step']==1
    assert prior['latest_w']['source_step']==2
    assert prior['latest_assessment']['source_step']==3
    assert prior['latest_consultation_a']['source_step']==4
    authored=prior['latest_consultation_a']
    assert authored['summary_truncated'] and authored['limitations_truncated']
    assert authored['limitations_omitted_count']==1
    assert authored['scientific_result']==dict(path='inputs/history/nodes/original/004/science.json',pointer='/scientific_result')
    assert authored['original']=='inputs/history/nodes/original/004/scientific-original.json'
    assert len((json.dumps(prior,ensure_ascii=False,indent=2)+'\n').encode())<=history.MAX_PAGE_BYTES
    assert private_value not in json.dumps(prior)
    assert set(authored)=={'source_step','source_role','summary','summary_truncated',
        'limitations','limitations_truncated','limitations_omitted_count',
        'science','original','scientific_result'}
    assert {'version','latest_w','latest_h','latest_assessment','latest_consultation_a',
        'current_author','candidates','previous','scope'} <= prior.keys()
    assert 'unresolved_questions' not in prior


def test_formal_review_does_not_replace_assessment():
    prior=lineage.research_navigation({},dict(step=1,role='A'),
        dict(summary='Assessment',scientific_result='Evidence judgment',limitations=[],next_action='finish'),node_path='nodes/o/001')
    following=lineage.research_navigation(prior,dict(step=2,role='A',purpose='formal_review'),
        dict(summary='Exact-subject review',scientific_result='Subject only',limitations=[]),node_path='nodes/o/002')
    assert following['latest_assessment']==prior['latest_assessment']


def test_current_research_index_links_complete_accepted_original(tmp_path):
    root=scene(tmp_path)
    original='Complete authored scientific understanding '*200
    finish(root,1,'H',[],text=original,summary='Competing explanations',action='experiment')
    job=c.build_job(root,2,'W',[1])
    work=c.workspace(root,2)
    task=c.read(work/'science-task.json')
    assert task['lineage']['indexes']['research']==job['history']['view']['indexes']['research']
    public=accepted_prefix.visibility(root,accepted_prefix.for_job(job))
    # These are logical readonly input paths; the final native mount maps the
    # existing accepted-public directory, without copying it into the workspace.
    logical_history=work/'inputs/history'
    argv=shared_input_views.mount_arguments(root,job,work,include_skills=False)
    assert any(argv[index:index+3]==['--ro-bind',str(public),str(logical_history)]
        for index in range(len(argv)-2))
    research_path=public/(work/job['history']['view']['indexes']['research']).relative_to(logical_history)
    research=research_memory.expand_navigation(c.read(research_path))
    source=research['latest_h']
    assert source['source_step']==1 and source['source_role']=='H'
    assert c.read(public/(work/source['original']).relative_to(logical_history))['scientific_result']==original
    assert c.read(public/(work/source['science']).relative_to(logical_history))['scientific_result']==original
    assert not {'latest_w','latest_assessment'} & research.keys()
    assert (public/(work/source['original']).relative_to(logical_history)).stat().st_mode & 0o222 == 0


@pytest.mark.parametrize('version',[None,2,c.TASK_VIEW_VERSION])
def test_task_view_marker_selects_current_producer_and_diagnoses_unsupported_versions(tmp_path,version):
    from scidiscovery.research_loop import accepted_budget
    root=scene(tmp_path)
    job=c.build_job(root,1,'H',[])
    assert job['task_view_version']==c.TASK_VIEW_VERSION
    task=c.science_view(job,root)
    assert 'public_root' not in task
    originals={path:path.read_bytes() for path in c.task_paths(root,1).values()}
    if version is None:job.pop('task_view_version')
    else:job['task_view_version']=version
    historical=dict(task,public_root=job['public_root']) if version is None else task
    if version==c.TASK_VIEW_VERSION:
        shared_input_views.validate_task_from_facts(job,historical)
        c.require_task_view_version(job)
        with pytest.raises(ValueError,match='changed its input binding'):
            shared_input_views.validate_task_from_facts(job,dict(task,public_root=job['public_root']))
    else:
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view shape'):
            shared_input_views.validate_task_from_facts(job,historical)
        with pytest.raises(ValueError,match='Unsupported frozen scientific task view version'):
            c.require_task_view_version(job)
    retained=c.read_accepted_task(root,1,head=accepted_budget.read(root),members=('science_task',))
    assert retained['science_task']==json.loads(originals[c.workspace(root,1)/'science-task.json'])
    assert all(path.read_bytes()==raw for path,raw in originals.items())


@pytest.mark.parametrize('role',['H','W','A','E'])
def test_accepted_recent_excerpt_is_explicit_and_complete_original_is_readable_for_every_role(tmp_path,role):
    root=scene(tmp_path)
    summary='a'+'科学视图🙂'*120
    limitations=['a'+'约束🙂'*70,'a'+'来源🙂'*70,'Third limitation','Fourth limitation','Fifth limitation']
    original='Complete authored scientific result with unresolved evidence.'
    finish(root,1,'H',[],text=original,summary=summary,limitations=limitations,action='experiment')
    job=c.build_job(root,2,role,[1])
    work=c.workspace(root,2)
    view=c.read(work/'science-task.json')
    assert len((json.dumps(view['lineage'],ensure_ascii=False,indent=2)+'\n').encode())<=history.MAX_BRIEF_BYTES
    parent=view['parents'][0]
    public=accepted_prefix.visibility(root,accepted_prefix.for_job(job))
    logical_history=work/'inputs/history'
    research=research_memory.expand_navigation(c.read(public/(work/view['lineage']['indexes']['research']).relative_to(logical_history)))
    source=research['latest_h']
    if role=='W':
        # W receives the assigned H return itself; the same-node excerpt is not repeated.
        assert parent['scientific_result']==original and 'recent' not in view['lineage']
        assert parent['limitations']
    else:
        recent=view['lineage']['recent']
        assert len(recent)==1
        excerpt=recent[0]
        assert excerpt['summary']=='a'+'科学视图🙂'*23+'科学视图'
        assert len(excerpt['summary'].encode())<=384 and excerpt['summary_truncated']
        assert all(len(text.encode())<=160 for text in excerpt['limitations'])
        assert excerpt['limitations']==['a'+'约束🙂'*15+'约束','a'+'来源🙂'*15+'来源']
        assert excerpt['limitations_truncated'] and excerpt['limitations_omitted_count']==3
        # The same producer publishes the compact default and research excerpts.
        for field in ('summary','summary_truncated','limitations','limitations_truncated','limitations_omitted_count'):
            assert excerpt[field]==source[field]
    for field in ('science','original'):
        complete=c.read(public/(work/source[field]).relative_to(logical_history))
        assert complete['summary']==summary and complete['limitations']==limitations
        assert complete['scientific_result']==original


@pytest.mark.process_e2e
def test_research_candidate_shortcut_reaches_unnominated_candidate_through_previous_index(tmp_path):
    observer=tmp_path/'observer.py'
    observer.write_text('''import json,sys
request=json.load(sys.stdin)
rows=[dict(id='retained',label='Unnominated retained candidate',implementation=None,evaluation_key='fixture',metric=.5,direction='max',status='ok',evidence=['fixture-observation.json'])] if request['step']==1 else []
print(json.dumps(dict(candidates=rows,current_candidate=None,actual_submission=None,coverage=dict(status='complete',note='Fixture observation'))))
''')
    root=scene(tmp_path,observer=dict(adapter=str(observer),config={}))
    # Observer proofs name exact instance originals, rather than workspace aliases.
    c.write(root/'fixture-observation.json',dict(observable='Fixture retained measurement',value=.5))
    finish(root,1,'H',[],action='experiment')
    observed=c.read(root/'host-history/observations/001.json')
    assert [row['id'] for row in observed['candidates']]==['retained'], observed
    assert not observed.get('diagnostic') and not observed.get('candidate_diagnostics'), observed
    finish(root,2,'W',[1])
    job=c.build_job(root,3,'A',[2])
    public=accepted_prefix.visibility(root,accepted_prefix.for_job(job))
    view=c.read(c.workspace(root,3)/'science-task.json')['lineage']
    assert view['candidates']['count']==1, observed
    def read_logical(path):
        assert path.startswith('inputs/history/')
        return c.read(public/path.removeprefix('inputs/history/'))
    research=research_memory.expand_navigation(read_logical(view['indexes']['research']))
    assert research['candidates']==view['indexes']['candidates']
    current=read_logical(research['candidates'])
    assert current['step']==2 and not any(row['kind']=='candidate' for row in current['entities'])
    previous=c.read(public/current['previous'])
    candidates=[row for row in previous['entities'] if row['kind']=='candidate']
    assert len(candidates)==1, dict(entities=previous['entities'],observation=observed)
    candidate=candidates[0]
    retained=read_logical(candidate['page'])['observation']
    assert retained['label']=='Unnominated retained candidate'
    assert not {'evidence','proofs','snapshot','binding','origin_identity','source_ref'} & retained.keys()
    assert str(root) not in json.dumps(retained)
    nominations=read_logical('inputs/history/breadth-table.json')['nominations']
    assert 'representatives' not in nominations and 'extras' not in nominations


def test_consultation_recommendation_text_does_not_enter_candidate_admission(monkeypatch):
    from scidiscovery.research_loop import candidate_refs
    def forbidden(*args,**kwargs):
        raise AssertionError('Consultation must not resolve recommendation qualification')
    monkeypatch.setattr(candidate_refs,'is_available',forbidden)
    assert history.validate_recommendation(
        dict(role='A',purpose='worker_consultation',handoff_protocol=30),
        dict(candidate_recommendation='unavailable-author-text'))==[]

def test_breadth_navigation_shares_defaults_and_keeps_foreign_originals(tmp_path):
    branch=dict(goal_id='local',settings_ref=dict(path='/local/settings.json'))
    foreign=dict(goal_id='parent',settings_ref=dict(path='/parent/settings.json'))
    mechanisms={}
    for n,origin in enumerate((branch,foreign),1):
        ref=f'w{n:03d}.local'
        mechanisms[ref]=dict(source_origin_identity=origin,source_step=n,source_role='W',ordinal=n,
            label='Check',minimal_test='Check' if n==1 else 'Measure noise',status='pending',
            origin_ref=dict(goal_id=origin['goal_id'],source_step=n,source_role='W',mechanism_ref=ref),
            participated_cycles=0)
    summary=dict(table=dict(ordinals=list(mechanisms),mechanisms=mechanisms,
        nominations=dict(source_step=None,by_mechanism_ref={},latest_extras=[])))
    accepted_prefix._publish_breadth(tmp_path,summary,branch=branch)
    page=c.read(tmp_path/'breadth-table.json')
    left,right=page['mechanisms']
    assert page['mechanism_defaults']==dict(source_role='W',participated_cycles=0)
    assert left['minimal_test']==left['label']=='Check'
    assert 'origin_ref' not in left and 'scope' not in left
    assert right['origin_ref']==mechanisms['w002.local']['origin_ref'] and right['minimal_test']=='Measure noise'
    for name,n,row in [('local',1,left),('parent',2,right)]:
        assert page['original_base']+row['original']==f'inputs/history/nodes/{name}/{n:03d}/scientific-original.json'
    assert page['nominations']==dict(pending_mechanisms=list(mechanisms))
