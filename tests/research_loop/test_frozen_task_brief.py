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


def test_worker_guidance_explains_how_to_edit_a_sealed_source_copy():
    text=guidance.ADVISORY_WORKER_FIRST['W']
    assert 'cp --no-preserve=mode' in text and 'chmod u+w on the working copy' in text
