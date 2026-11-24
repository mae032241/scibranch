"""Bounded public task text from frozen producer values, without renderer reads."""
from copy import deepcopy
from pathlib import Path

import pytest

from scidiscovery.research_loop import contracts as c, guidance, native


def task_values(goal='Original objective',updates=()):
    materials=[dict(path='inputs/global/objective.md',size_bytes=len(goal.encode()))]
    materials.extend(dict(path=path,size_bytes=len(text.encode())) for path,text in updates)
    job=dict(goal_text=goal,global_materials=materials,
        global_update_texts=[dict(path=path,text=text) for path,text in updates])
    task={'global':dict(objective=materials[0]['path'],updates=[path for path,_ in updates])}
    return job,task


def test_direct_brief_inlines_only_assigned_frozen_update_text_without_reads(monkeypatch):
    path='inputs/global/updates/001.md';text='Use /app/remap/remapper.py; retain the declared delivery format.\n'
    job,task=task_values(updates=[(path,text)])
    job['global_update_texts'].append(dict(path='inputs/global/updates/unassigned.md',text='Unassigned'))
    original=deepcopy((job,task))
    monkeypatch.setattr(c,'response_instructions',lambda job:{})
    def forbidden(*args,**kwargs):pytest.fail('The brief renderer acquired new filesystem observations')
    for name in ('read_text','read_bytes','stat','resolve'):monkeypatch.setattr(Path,name,forbidden)
    brief=native._direct_task_brief(job,task)
    assert brief['objective_text']==job['goal_text']
    assert brief['global_update_texts']==[dict(path=path,text=text)]
    assert brief['global']==task['global']
    assert (job,task)==original


@pytest.mark.parametrize('goal_bytes',[0,native.MAX_INLINE_GOAL_BYTES-3,native.MAX_INLINE_GOAL_BYTES+1])
def test_direct_brief_keeps_update_utf8_and_combined_text_bounds(monkeypatch,goal_bytes):
    updates=[('inputs/global/updates/001.md','研'*1366),
        ('inputs/global/updates/002.md','研'),('inputs/global/updates/003.md','a'*3900)]
    job,task=task_values(goal='g'*goal_bytes,updates=updates)
    monkeypatch.setattr(c,'response_instructions',lambda job:{})
    brief=native._direct_task_brief(job,task)
    inline=brief.get('global_update_texts',[])
    size=sum(len(row['text'].encode()) for row in inline)
    assert size<=4096
    assert size+len(brief.get('objective_text','').encode())<=native.MAX_INLINE_GOAL_BYTES
    assert brief['global']['updates']==[path for path,_ in updates]
    if goal_bytes>native.MAX_INLINE_GOAL_BYTES:
        assert not inline and brief['objective_original']['path']=='inputs/global/objective.md'
    elif goal_bytes==0:
        assert inline==[dict(path=updates[1][0],text=updates[1][1]),dict(path=updates[2][0],text=updates[2][1])]


def test_compact_status_counts_preserve_unknown_and_nonzero_values_without_mutation():
    facts=dict(status_counts=dict(known_success=1,known_failed=0,unknown=None,
        running=False,queued=-1),observed_calls=1)
    original=deepcopy(facts)
    assert c._compact_model_view(facts)==dict(status_counts=dict(known_success=1,unknown=None,
        running=False,queued=-1),observed_calls=1)
    assert c._compact_model_view(dict(status_counts=None))==dict(status_counts=None)
    assert facts==original


def test_historical_task_without_frozen_updates_keeps_original_navigation(monkeypatch):
    job,task=task_values(updates=[('inputs/global/updates/001.md','Original update')])
    job.pop('global_update_texts')
    monkeypatch.setattr(c,'response_instructions',lambda job:{})
    brief=native._direct_task_brief(job,task)
    assert 'global_update_texts' not in brief and brief['global']==task['global']
    job.pop('goal_text')
    assert native._direct_task_brief(job,task) is None


@pytest.mark.parametrize('role',['W','A'])
@pytest.mark.parametrize('same_original',[True,False])
def test_direct_brief_deduplicates_navigation_and_keeps_distinct_evidence(monkeypatch,role,same_original):
    job,task=task_values()
    job['role']=role
    monkeypatch.setattr(c,'response_instructions',lambda job:{})
    source=dict(original='inputs/parents/001/conclusion.json',source_step=1,source_role='W')
    memory_source=source if same_original else dict(source,original='inputs/history/002/science.json')
    scope=dict(kind='lineage',step=3)
    navigation=dict(path='inputs/history/research.json')
    other_navigation=navigation if same_original else dict(path='inputs/history/notes.json')
    task['lineage']=dict(research_preview=dict(source=source,memory_source=memory_source,question='Retained question'))
    task['parents']=[dict(conclusion=source['original'],history_alias='inputs/history/001/science.json',
        summary='Observed finding',scientific_result='Observed finding',limitations=['Unverified transfer'])]
    task['execution_facts']=dict(scope=scope,source_cutoff=2,node_count=1,navigation=navigation,
        calls=[dict(call_id='original-call',status='unknown')])
    task['research_notes']=dict(scope=scope,source_cutoff=2,node_count=1,navigation=other_navigation,
        notes=[dict(text='Retained competing explanation')])
    original=deepcopy(task)

    brief=native._direct_task_brief(job,task)

    preview=brief['lineage']['research_preview']
    assert preview['source']==source and preview['question']=='Retained question'
    assert preview.get('memory_source')==(None if same_original else memory_source)
    assert brief['parents']==[dict(conclusion=source['original'],scientific_result='Observed finding',
        limitations=['Unverified transfer'])]
    assert brief['execution_facts']==task['execution_facts']
    assert brief['research_notes']['notes']==task['research_notes']['notes']
    assert brief['research_notes'].get('navigation')==(None if same_original else other_navigation)
    assert task==original


@pytest.mark.parametrize('role',['W','A'])
@pytest.mark.parametrize('result,summarized,summary_truncated,result_truncated',[
    ('Measured result.\n\nThe control still fails on thin meshes.',True,False,False),
    ('Measured result. The control still fails on thin meshes.',False,False,False),
    ('Measured result.\n\nThe control still fails on thin meshes.',False,False,True),
    ('Measured result.\n\nThe control still fails on thin meshes.',False,True,False),
    ('A different measured result.\n\nThe control still fails on thin meshes.',False,False,False),
])
def test_direct_brief_omits_only_a_whole_repeated_parent_summary(monkeypatch,role,result,summarized,summary_truncated,result_truncated):
    job,task=task_values()
    job['role']=role
    monkeypatch.setattr(c,'response_instructions',lambda job:{})
    parent=dict(conclusion='inputs/parents/001/conclusion.json',summary='Measured result.',
        scientific_result=result,limitations=['Only public controls were tested.'],
        evidence=[dict(path='inputs/parents/001/artifacts/control.csv',size_bytes=12)])
    if summary_truncated:parent['summary_truncated']=True
    if result_truncated:parent['scientific_result_truncated']=True
    task['parents']=[parent]
    original=deepcopy(task)

    rendered=native._direct_task_brief(job,task)['parents'][0]

    assert ('summary' not in rendered)==summarized
    if not summarized:assert rendered['summary']==parent['summary']
    assert rendered['scientific_result']==result
    assert rendered['limitations']==parent['limitations'] and rendered['evidence']==parent['evidence']
    assert rendered['conclusion']==parent['conclusion']
    assert task==original


def test_worker_guidance_explains_how_to_edit_a_sealed_source_copy():
    text=guidance.ADVISORY_WORKER_FIRST['W']
    assert 'cp --no-preserve=mode' in text and 'chmod u+w on the working copy' in text


def test_legacy_developer_bytes_are_reused_only_with_the_same_rules_and_required_fields():
    import json
    job,task=task_values()
    job.update(role='W',step=1,native_role_instruction='Retained W role',research_strategy_version=3)
    task.update(c.response_instructions(job))
    rules=c.response_instructions(job)
    legacy=(job['native_role_instruction']+'\nCurrent response rules; scope binds: '
        +json.dumps(rules,ensure_ascii=False,separators=(',',':'))
        +'\nRequired: summary/scientific_result:text; limitations:text[]; stage_intent:continue|handoff|revise_h|review|decision')
    intent=dict(context_mode='same_context',output_repair=dict(code='layout',diagnostic='Correct the response.'))
    def render(**updates):
        return native.render_scientific_request(dict(job,**updates),task,intent,
            backend_name='codex',instruction_transport='developer',retained_instruction=legacy)
    prompt,instruction,_=render()
    assert instruction==legacy and native.OUTPUT_REPAIR_INSTRUCTION in prompt
    assert render(step=3)[1]!=legacy
    prompt,instruction,schema=render(optional_worker_summary=True)
    assert instruction!=legacy
    assert 'summary' not in schema['required']
    assert 'Required: scientific_result:text; limitations:text[]; stage_intent:' in prompt
    assert 'Optional: summary:text' in prompt
