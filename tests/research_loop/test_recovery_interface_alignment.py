"""Rare recovery consumers retain current accepted facts and exact originals."""
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import (
    accepted_budget, accepted_prefix, budget, contracts as c,
    delivery, engineering, execution_inputs, experiment_client, history,
    preparation_recovery, qualification,
)


@pytest.mark.parametrize('kind', ['code_version', 'tcad'])
def test_direct_input_uses_saved_preparation_without_live_payload_reads(
        tmp_path, monkeypatch, kind):
    prepared = dict(name='retained-call', local_path=str(tmp_path / 'retired-packet'),
        size_bytes=17, media_type='application/octet-stream')
    script = dict(path=prepared['local_path'], size_bytes=17, file_stat=[1, 2, 17, 4])
    accepted = (dict(code_version={'commit': 'retained'}) if kind == 'code_version'
        else dict(tcad=dict(prepared=dict(prepared, file_stat=script['file_stat'])),
            script=script))
    value = dict(acceptance_base=accepted, prepared=prepared)

    def forbidden(*args, **kwargs):
        raise AssertionError('Historical preparation reopened live payload acceptance')
    monkeypatch.setattr(experiment_client, '_observe_payload_path', forbidden)

    config = dict(worker_view_version=1)
    assert preparation_recovery._direct_input(value, config)
    if kind == 'tcad':
        accepted['tcad']['prepared']['size_bytes'] += 1
        with pytest.raises(preparation_recovery.PreparationError):
            preparation_recovery._direct_input(value, config)
    assert not (tmp_path / 'retired-packet').exists()


@pytest.mark.parametrize('selected', [False, True])
def test_observer_source_validation_compares_canonical_job_and_keeps_identity_check(
        tmp_path, monkeypatch, selected):
    job = dict(step=2, role='W', direct_materials=[], material_refs=[])
    if selected:
        group = dict(list_ref=dict(origin_identity=dict(goal_id='source'), step=1,
            path='original-producer-seal'), ids=['H001-I001'])
        material = dict(path='inputs/parents/001/artifacts/code.py', source='retained-code',
            size_bytes=4)
        job.update(direct_materials=[material], material_refs=[group], selected_inputs=[
            dict(label='Original implementation', origin_step=1,
                origin_result_ref=dict(path='original-result'), material=material,
                material_ref=dict(list_ref=group['list_ref'], id='H001-I001'))])
    jobs = tmp_path / 'jobs'
    jobs.mkdir()
    path = jobs / '002.json'
    c.write(path, c.job_record(job))
    raw = tmp_path / 'science-output.json'
    raw.write_text('{}\n')
    contract = dict(contract=execution_inputs.source_contract())
    policy = dict(history_observer=dict(source_contract=contract))
    view = dict(exact_original='preserved')
    observed = dict(binding=dict(source_ref=c.file_ref(raw)), input_sources=dict(
        contract=contract, job=qualification._ref(tmp_path, path),
        raw=qualification._ref(tmp_path, raw), view=view))
    monkeypatch.setattr(c, 'settings', lambda root, job: policy)
    monkeypatch.setattr(c, '_execution_raw', lambda root, step: raw)
    def validate(root, owner, authored_view, **kwargs):
        assert owner == job and authored_view == view
        return dict(complete=True, original=authored_view['exact_original'])
    monkeypatch.setattr(execution_inputs, 'validate_source_view', validate)

    assert history.observer_input_sources(tmp_path, job, observed) == dict(
        complete=True, original='preserved')
    c.write(path, dict(c.job_record(job), role='H'))
    monkeypatch.setattr(execution_inputs, 'validate_source_view',
        lambda *args, **kwargs: pytest.fail('Changed original must fail before source validation'))
    with pytest.raises(qualification.IntegrityError):
        history.observer_input_sources(tmp_path, job, observed)


@pytest.mark.parametrize('worker_role,expected', [('W', True), ('H', False)])
def test_engineering_request_resolves_candidate_from_current_frozen_prefix(
        tmp_path, monkeypatch, worker_role, expected):
    origin_identity = dict(goal_id='original', settings_ref=dict(path=str(tmp_path / 'settings.json')))
    prefix = dict(version=1, cutoff=2, count=2)
    decision = dict(step=3, role='A', history=dict(prefix=prefix, inputs=[], view={}))
    worker = dict(step=2, role=worker_role,
        engineering_repair=dict(original_candidate='first-original'))
    member = dict(step=2, seal_ref=dict(path='exact-retained-worker-seal'))
    monkeypatch.setattr(engineering.originals, 'node', lambda root, step: SimpleNamespace(step=step))
    monkeypatch.setattr(engineering.originals, 'source_job',
        lambda owner: decision if owner.step == 3 else worker)

    def candidate(root, selected, identity):
        assert selected == prefix and identity == 'retained-candidate'
        return dict(first_step=2, origin_identity=origin_identity)

    def membership(root, selected, step, *, origin):
        assert selected == prefix and step == 2 and origin == origin_identity
        return member

    monkeypatch.setattr(accepted_prefix, 'candidate', candidate)
    monkeypatch.setattr(accepted_prefix, 'member', membership)
    failure = (dict(status='engineering_error', cleanup_confirmed=True,
        recovery='author_repair', note='missing_implementation'), tmp_path / 'failure.json',
        dict(candidate_id='retained-candidate', source=dict(objects={})))

    result = engineering._request(tmp_path, 3, failure)

    if expected:
        assert result['source'] == member
        assert result['candidate_id'] == 'retained-candidate'
        assert result['original_candidate'] == 'first-original'
        assert result['failure'] == dict(path='failure.json')
    else:
        assert result is None


@pytest.mark.parametrize('retained_job', [False, True])
def test_engineering_closeout_sources_reuse_one_head_for_reserved_successor(
        tmp_path, monkeypatch, retained_job):
    revision = dict(revision=1, path='frozen-policy.json')
    reservation = dict(step=5, configuration_revision=revision)
    bindings = tmp_path / 'host-control/configuration/bindings'
    bindings.mkdir(parents=True)
    c.write(bindings / '000005.json', reservation)
    job = dict(step=5, role='A', configuration_revision=revision)
    if retained_job:
        (tmp_path / 'jobs').mkdir()
        c.write(tmp_path / 'jobs/005.json', job)
    begin = dict(source_cutoff=3,
        delivery_sources=dict(source_nodes=[dict(step=2, seal_ref=dict(path='original-seal'))]))

    class Head(dict):
        parent = None

        def row(self, name):
            assert name == 'configuration-binding/000005'
            return reservation

    # A second read would select a different mutable head.
    heads = iter([Head(seq=7)])
    monkeypatch.setattr(accepted_budget, 'read', lambda root: next(heads))
    def closeout(root, *, events):
        assert len(events) == 7
        return dict(begin=begin)
    monkeypatch.setattr(budget, 'closeout_state', closeout)
    monkeypatch.setattr(engineering, 'steps', lambda root, before_step: [4])
    monkeypatch.setattr(engineering.originals, 'node', lambda root, step: SimpleNamespace(step=step))
    monkeypatch.setattr(engineering.history, 'source_seal_ref', lambda owner: dict(path='repaired-seal'))
    def catalogue(root, nodes, *, job):
        return dict(job=job, source_nodes=nodes)
    monkeypatch.setattr(delivery, 'catalogue_sources', catalogue)

    result = engineering.sources(tmp_path, 5)

    assert result == dict(job=job if retained_job else reservation,
        source_nodes=[*begin['delivery_sources']['source_nodes'],
            dict(step=4, seal_ref=dict(path='repaired-seal'))])
