"""Explicit scientific candidate choice and side-effect-free catalogue; zero models."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import selection, shortlist

REPO = Path(__file__).resolve().parents[2]
OBSERVER = REPO / 'plugins/cov_execution/cov_execution/observer.py'


def cand(cid, metric, key='v1', status='ok'):
    return dict(id=cid, label=cid, evaluation_key=key, metric=metric, direction='max', status=status)


def rec(step, role, candidates=(), recommendation=None, audit=False):
    return dict(step=step, role=role, recommendation=recommendation, coverage='complete' if candidates else None,
                candidates=list(candidates), current_candidate=None, actual_submission=None, **(dict(audit_request=True) if audit else {}))


def test_candidate_catalogue_preserves_every_identity_and_metric_changes_cannot_reorder():
    rows=[cand('tie-a', .9), cand('tie-b', .9), cand('unscored', None), cand('other-version', 900, key='v2'),
          cand('failed', None, status='failed'), cand('unknown', None, status='unknown')]
    records=[rec(2,'W',rows),rec(3,'A',recommendation='tie-b')]
    original=selection.shortlist(records)
    assert [row['candidate_id'] for row in original['members']]==[row['id'] for row in rows]
    changed=[dict(row,metric=-1000 if row['metric'] is not None else None) for row in rows]
    again=selection.shortlist([rec(2,'W',changed),rec(3,'A',recommendation='tie-b')])
    assert [row['candidate_id'] for row in again['members']]==[row['id'] for row in rows]
    assert all(not ({'rank','reasons','default'} & set(row)) for row in original['members'])


def test_selection_policy_rejects_ranking_options_and_obsolete_versions():
    current = shortlist.policy(dict(version=2))
    with pytest.raises(ValueError):
        shortlist.policy(dict(current, shortlist_k=1))
    with pytest.raises(ValueError):
        shortlist.policy(dict(current, version=1))


def test_non_public_or_changed_candidate_facts_are_rejected():
    with pytest.raises(ValueError):selection.shortlist([rec(2,'W',[dict(cand('P',1),hidden_score=1)])])
    with pytest.raises(ValueError):selection.shortlist([rec(2,'W',[cand('P',1)]),rec(3,'W',[cand('P',2)])])
