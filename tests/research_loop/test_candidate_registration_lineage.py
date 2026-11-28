"""Registered candidates retain originals and resolve within the frozen cut."""
import pytest

from scidiscovery.research_loop import (accepted_budget, accepted_prefix, accepted_search,
    candidate_refs, contracts as c, experiments, generic_results, protocol, stopped_candidates)


def _prefix(tmp_path, monkeypatch):
    prefix=accepted_prefix.empty(tmp_path,dict(goal_id='branch'))
    prefix.update(count=3,cutoff=3)
    (tmp_path/prefix['visibility_root']['path']).mkdir(parents=True)
    c.write(tmp_path/accepted_prefix.MEMBERS/'branch/candidate-short-alias-version.json',dict(version=1))
    rows={}
    monkeypatch.setattr(accepted_budget,'search_row',lambda root,key:rows.get(key))
    def add(step,identity,reference):
        row=dict(first_step=step,origin_identity=prefix['branch'],
            observation=dict(id=identity),public_reference=reference)
        rows[accepted_search.key('candidate',identity)]=row
        c.write(accepted_prefix._member_path(tmp_path,prefix,prefix['branch'],step),
            dict(branch=prefix['branch'],origin_identity=prefix['branch'],step=step,ordinal=step))
        accepted_prefix._publish_candidate_alias(tmp_path,prefix,reference,identity,first_step=step)
        return row
    return prefix,add


def test_real_prefix_short_aliases_respect_frozen_cut_and_cross_step_ambiguity(tmp_path,monkeypatch):
    prefix,add=_prefix(tmp_path,monkeypatch)
    first=add(1,'candidate-one','W001-C001/artifacts/model.bin')
    job=dict(worker_view_version=1,history=dict(prefix=prefix))
    assert candidate_refs.resolve_reference(tmp_path,job,'C1')=='candidate-one'
    assert candidate_refs.resolve_reference(tmp_path,job,'W001-C1')=='candidate-one'
    assert accepted_prefix.candidate(tmp_path,prefix,'W001-C001/artifacts/model.bin')==first
    add(2,'candidate-two','W002-C001/artifacts/model.bin')
    add(3,'candidate-three','W003-C001/artifacts/model.bin')
    with pytest.raises(ValueError,match='ambiguous'):
        candidate_refs.resolve_reference(tmp_path,job,'C001')
    old=dict(job,history=dict(prefix=dict(prefix,count=1,cutoff=1)))
    assert candidate_refs.resolve_reference(tmp_path,old,'C001')=='candidate-one'
    assert candidate_refs.resolve_reference(tmp_path,job,'W002-C001')=='candidate-two'


def test_stopped_candidate_short_alias_cannot_hide_accepted_prefix_hit(tmp_path,monkeypatch):
    prefix,add=_prefix(tmp_path,monkeypatch)
    add(1,'candidate-one','W001-C001/artifacts/model.bin')
    ref='W004-C001/artifacts/model.bin'
    job=dict(worker_view_version=1,history=dict(prefix=prefix),stopped_candidates=dict(
        candidates=[dict(candidate_id='candidate-four',reference=ref)],
        candidate_references={'candidate-four':ref}))
    with pytest.raises(ValueError,match='ambiguous'):
        candidate_refs.resolve_reference(tmp_path,job,'C001')
    assert candidate_refs.resolve_reference(tmp_path,job,'W004-C001')=='candidate-four'


def test_legacy_prefix_requires_full_reference_before_selecting_stopped_short_alias(tmp_path,monkeypatch):
    prefix,add=_prefix(tmp_path,monkeypatch)
    add(1,'candidate-one','W001-C001/artifacts/model.bin')
    (tmp_path/accepted_prefix.MEMBERS/'branch/candidate-short-alias-version.json').unlink()
    ref='W004-C001/artifacts/model.bin'
    job=dict(worker_view_version=1,history=dict(prefix=prefix),stopped_candidates=dict(
        candidates=[dict(candidate_id='candidate-four',reference=ref)],
        candidate_references={'candidate-four':ref}))
    with pytest.raises(ValueError,match='full listed scientific reference'):
        candidate_refs.resolve_reference(tmp_path,job,'C001')
    assert candidate_refs.resolve_reference(tmp_path,job,ref)=='candidate-four'
    assert candidate_refs.resolve_reference(tmp_path,job,'W001-C001/artifacts/model.bin')=='candidate-one'


def _selection_job(prefix):
    return dict(role='W',step=4,handoff_protocol=protocol.CURRENT,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,lineage_projection_version=1,
        direct_materials=[],history=dict(prefix=prefix),selected_inputs=[dict(label='former selection')])


@pytest.mark.parametrize('unresolved',['ambiguous','legacy'])
def test_explicit_short_candidate_selection_reports_unresolved_without_fallback(tmp_path,monkeypatch,unresolved):
    prefix,add=_prefix(tmp_path,monkeypatch)
    add(1,'candidate-one','W001-C001/artifacts/model.bin')
    if unresolved=='ambiguous':
        add(2,'candidate-two','W002-C001/artifacts/model.bin')
    else:
        (tmp_path/accepted_prefix.MEMBERS/'branch/candidate-short-alias-version.json').unlink()
    diagnostics=[]
    assert c._accept_selected_inputs(tmp_path/'project/nodes/004',
        dict(implementation_selection=['C001']),_selection_job(prefix),diagnostics)==[]
    assert diagnostics==[dict(code='implementation_unresolved',subject='C001')]


@pytest.mark.parametrize('damage',['index_version','missing_original','missing_candidate_row'])
def test_explicit_short_candidate_selection_keeps_original_integrity_failures_hard(tmp_path,monkeypatch,damage):
    prefix,add=_prefix(tmp_path,monkeypatch)
    add(1,'candidate-one','W001-C001/artifacts/model.bin')
    if damage=='index_version':
        c.write(tmp_path/accepted_prefix.MEMBERS/'branch/candidate-short-alias-version.json',dict(version=2))
    elif damage=='missing_original':
        accepted_prefix._member_path(tmp_path,prefix,prefix['branch'],1).unlink()
    else:
        monkeypatch.setattr(accepted_budget,'search_row',lambda root,key:None)
    diagnostics=[]
    with pytest.raises((ValueError,FileNotFoundError)) as failure:
        c._accept_selected_inputs(tmp_path/'project/nodes/004',
            dict(implementation_selection=['C001']),_selection_job(prefix),diagnostics)
    assert not isinstance(failure.value,candidate_refs.UnresolvedCandidateReference)
    assert diagnostics==[]


def _stopped_registration(tmp_path):
    root=tmp_path
    declaration=dict(artifact='artifacts/model.bin')
    call='call-one'
    scope=dict(step=1)
    registration=root/'registration.json'
    c.write(registration,dict(version=1,sequence=1,call_id=call,scope=scope,declaration=declaration))
    artifact=root/'model.bin'
    artifact.write_bytes(b'model')
    completed=root/'completed.json'
    c.write(completed,dict(result=dict(metrics=[])))
    job_path=root/'jobs/001.json'
    c.write(job_path,dict(role='W',step=1))
    def archived(path):
        return dict(experiments.proof(path),retention='archived',snapshot=str(path))
    row=dict(call_id=call,scope=scope,originals=[],outputs=[dict(archived(artifact),name='model.bin')],
        completed=archived(completed),candidate_registrations=[dict(sequence=1,declaration=declaration,
            proof=archived(registration))])
    source=generic_results.source_from_originals(row,declaration,'candidate-one',
        dict(entry='run.py',snapshot_files=[]),c.read(completed),original_root=str(root))
    source['artifact_origin']=experiments.proof(artifact)
    reference='W001-C001/artifacts/model.bin'
    bundle=dict(version=1,source_step=1,job_ref=experiments.proof(job_path),items=[source],
        candidates=[dict(candidate_id='candidate-one',reference=reference,call_id=call,
            artifact='artifacts/model.bin')],candidate_references={'candidate-one':reference})
    return bundle,registration


@pytest.mark.parametrize('damage',['missing','same_size_changed'])
def test_stopped_registration_original_is_required_at_action_boundary(tmp_path,damage):
    bundle,registration=_stopped_registration(tmp_path)
    stopped_candidates.verify_originals(tmp_path,bundle,candidate_id='candidate-one')
    if damage=='missing':
        registration.unlink()
    else:
        raw=registration.read_bytes()
        registration.write_bytes(raw.replace(b'model.bin',b'other.bin'))
        assert registration.stat().st_size==len(raw)
    with pytest.raises((OSError,ValueError)):
        stopped_candidates.verify_originals(tmp_path,bundle,candidate_id='candidate-one')


def test_sidecar_without_registration_original_cannot_become_delivery_source(tmp_path):
    bundle,registration=_stopped_registration(tmp_path)
    source=bundle['items'][0]
    row=dict(call_id='call-one',scope=dict(step=1),originals=[],
        outputs=[dict(name='model.bin',retention='archived',snapshot=str(tmp_path/'model.bin'),size_bytes=5)],
        completed=dict(retention='archived',snapshot=str(tmp_path/'completed.json'),size_bytes=1),
        candidate_registrations=[dict(sequence=1,declaration=source['context']['candidate'])])
    with pytest.raises(ValueError,match='registration original unavailable'):
        generic_results.source_from_originals(row,source['context']['candidate'],'candidate-one',
            dict(entry='run.py',snapshot_files=[]),dict(result=dict(metrics=[])),original_root=str(tmp_path))


def test_cli_declared_metric_is_not_projected_as_candidate_measurement():
    declaration=dict(artifact='artifacts/model.bin',metric='score')
    row=dict(call_id='call-one',scope=dict(step=1),status='known_success',
        result_protocol=experiments.LOCAL_RESULT_PROTOCOL,completed={},
        outputs=[dict(name='model.bin')],execution=dict(result=dict(status='available',
            metrics=[dict(name='score',value=.9)],metric_sources=[dict(name='score',source='cli_declared')],
            outputs=[dict(path='artifacts/model.bin')],candidates=[declaration])))
    candidate,=generic_results.candidates([row])
    assert candidate['metric'] is None and candidate['evaluation_key'] is None


def test_is_available_returns_false_on_ambiguous_short_handle_and_stopped_conflict(tmp_path, monkeypatch):
    from scidiscovery.research_loop import accepted_budget, accepted_prefix, accepted_search, candidate_refs
    from test_scientific_guidance import prepare
    from test_history_handoff import finish

    root = prepare(tmp_path, None, research_strategy_version=3)
    finish(root, 1, 'W', [], files={'a.bin': 'a'})
    prefix = accepted_prefix.current(root)
    accepted_prefix._publish_candidate_alias(root, prefix, 'W001-C001/artifacts/a.bin', 'local-001-c1-001', first_step=1)
    accepted_prefix._publish_candidate_alias(root, prefix, 'W002-C001/artifacts/b.bin', 'local-002-c2-001', first_step=1)
    accepted_prefix._publish_candidate_alias(root, prefix, 'W001-C003/artifacts/a.bin', 'local-001-c3-001', first_step=1)
    rows = {
        accepted_search.key('candidate', 'local-001-c1-001'): dict(first_step=1, origin_identity=prefix['branch'],
            public_reference='W001-C001/artifacts/a.bin', observation=dict(id='local-001-c1-001')),
        accepted_search.key('candidate', 'local-002-c2-001'): dict(first_step=1, origin_identity=prefix['branch'],
            public_reference='W002-C001/artifacts/b.bin', observation=dict(id='local-002-c2-001')),
        accepted_search.key('candidate', 'local-001-c3-001'): dict(first_step=1, origin_identity=prefix['branch'],
            public_reference='W001-C003/artifacts/a.bin', observation=dict(id='local-001-c3-001')),
    }
    monkeypatch.setattr(accepted_budget, 'search_row', lambda r, name, **kw: rows.get(name))
    job = dict(step=2, role='A', worker_view_version=1, history=dict(prefix=prefix))
    # Two accepted producers share C001 -> must return False, never raise UnresolvedCandidateReference
    assert candidate_refs.is_available(root, job, 'C001') is False
    # Single accepted producer W001-C003 vs conflicting stopped candidate W004-C003 -> must return False
    assert candidate_refs.is_available(root, job, 'C003') is True
    job_stopped = dict(job, stopped_candidates=dict(candidates=[
        dict(candidate_id='local-004-c3-001', reference='W004-C003/artifacts/b.bin')]))
    assert candidate_refs.is_available(root, job_stopped, 'C003') is False
    assert candidate_refs.is_available(root, job_stopped, 'W004-C003/artifacts/b.bin') is True


def test_candidate_view_projects_candidate_ids_to_public_references(tmp_path):
    from test_scientific_guidance import prepare
    from scidiscovery.research_loop import experiment_client, protocol

    root = prepare(tmp_path, None, research_strategy_version=3)
    job = c.build_job(root, 1, 'W', [])
    records = experiment_client._record_directory_from_facts(root, 1, job)
    config = dict(record_dir=str(records), scope=protocol.stage_scope(root, job))
    viewed = experiments._candidate_view(
        config,
        dict(candidate_ids=['local-001-call1-001']),
        candidate_references={'local-001-call1-001': 'W001-C001/artifacts/model.bin'},
    )
    assert viewed['candidate_ids'] == ['W001-C001/artifacts/model.bin']
