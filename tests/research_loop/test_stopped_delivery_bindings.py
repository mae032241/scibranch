"""Restored and staged stopped candidates retain the exact frozen source map."""
import copy
from pathlib import Path

import pytest

from scidiscovery import execution_security as security
from scidiscovery.research_loop import contracts as c, delivery, experiments


@pytest.fixture
def stopped_delivery(tmp_path, monkeypatch):
    root = tmp_path / 'instance'
    (root / 'jobs').mkdir(parents=True)
    candidate_id = 'local-001-call-001'
    reference = 'W001-C001/artifacts/model.bin'

    def original(name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return experiments.proof(path)

    job_ref = original('jobs/001.json', b'{"role": "W", "step": 1}\n')
    artifact = original('originals/model.bin', b'exact candidate bytes')
    ledger = original('originals/completed.json', b'{"status": "known_success"}\n')
    harness = original('provider/harness.py', b'# exact provider input\n')
    runtime = original('provider/python', b'fixture runtime')
    declaration = dict(artifact='artifacts/model.bin', label='Original declaration')
    source = dict(candidate_id=candidate_id, status='audit_pending',
        context=dict(kind='managed_local_result', call_id='call', candidate=declaration),
        ledger=ledger, artifact_origin=artifact,
        objects={'artifact': artifact, 'outputs/model.bin': artifact})
    bundle = dict(version=1, source_step=1, job_ref=job_ref, items=[source],
        candidates=[dict(candidate_id=candidate_id, reference=reference,
            call_id='call', artifact='artifacts/model.bin')],
        candidate_references={candidate_id: reference}, scientific_results={},
        unresolved_calls=[], limitation='No scientific qualification.')
    job = dict(role='A', step=2, final_only=True, stopped_candidates=bundle)
    spec = dict(inputs=[dict(label='harness.py', **harness),
        dict(label='runtime-python', **runtime)], capabilities=[], config={})
    monkeypatch.setattr(delivery, '_adapter', lambda *args, **kwargs: spec)
    monkeypatch.setattr(delivery, '_settings', lambda *args, **kwargs:
        dict(storage_policy=None, handoff_protocol='fixture'))
    item = delivery._stopped_source(bundle, candidate_id, spec)
    refs = dict(catalogue=True, items=[dict(candidate_id=candidate_id)], source_nodes=[])
    key = security.request_digest(dict(candidate_id=candidate_id, step=2,
        configuration_revision=None))
    resolved = root / 'host-delivery/resolved' / (key + '.json')
    return root, job, spec, item, refs, resolved


def test_restored_and_staged_stopped_source_reuse_exact_map(stopped_delivery, tmp_path):
    root, job, spec, item, refs, resolved = stopped_delivery
    value = dict(items=[item], omitted_count=0, source_nodes=[])
    c.write(resolved, value)
    for attempt in range(2):
        assert delivery.selected_sources(root, refs, item['candidate_id'], job=job) == value
        stage = tmp_path / f'stage-{attempt}'
        request = delivery._staged(root, spec, item, 'operation', stage, job=job)
        assert request['object_refs'] == item['objects']
        assert 'runtime-python' not in request['object_refs']
        assert all((stage / 'inputs' / name).stat().st_size == 0 for name in item['objects'])


@pytest.mark.parametrize('mutation', [
    'artifact', 'ledger', 'artifact_origin', 'provider_input',
    'context', 'missing_object', 'extra_object', 'missing_provider_input', 'audit_required',
])
@pytest.mark.parametrize('boundary', ['restored', 'staged'])
def test_stopped_source_rejects_independent_bindings_with_identical_bytes(
        stopped_delivery, tmp_path, mutation, boundary):
    root, job, spec, original, refs, resolved = stopped_delivery
    item = copy.deepcopy(original)
    if mutation in {'artifact', 'ledger', 'artifact_origin', 'provider_input', 'extra_object'}:
        proof = (item['ledger'] if mutation == 'ledger' else
            item['artifact_origin'] if mutation == 'artifact_origin' else
            item['objects']['harness.py'] if mutation == 'provider_input' else
            item['objects']['artifact'])
        alternate = tmp_path / 'independent-original'
        alternate.write_bytes(Path(proof['path']).read_bytes())
        acquired = experiments.proof(alternate)
        assert acquired['path'] != proof['path']
        assert acquired['size_bytes'] == proof['size_bytes']
        replacement = {key: acquired[key] for key in ('path', 'size_bytes')}
        # This is independently valid delivery material; its bytes/size alone
        # cannot establish membership in the stopped task's frozen source.
        assert delivery._proof(root, replacement) == alternate
        if mutation in {'ledger', 'artifact_origin'}:
            item[mutation] = replacement
        else:
            name = {'artifact': 'artifact', 'provider_input': 'harness.py',
                'extra_object': 'extra.bin'}[mutation]
            item['objects'][name] = replacement
    elif mutation == 'context':
        item['context']['candidate']['label'] = 'Different declaration'
    elif mutation == 'missing_object':
        del item['objects']['outputs/model.bin']
    elif mutation == 'missing_provider_input':
        del item['objects']['harness.py']
    else:
        item['audit_required'] = True
    with pytest.raises(ValueError, match='differs from its frozen stopped original'):
        if boundary == 'restored':
            c.write(resolved, dict(items=[item], omitted_count=0, source_nodes=[]))
            delivery.selected_sources(root, refs, item['candidate_id'], job=job)
        else:
            delivery._staged(root, spec, item, 'operation', tmp_path / 'stage', job=job)


def test_legacy_source_without_stopped_bundle_keeps_existing_verification(tmp_path):
    delivery._verify_selected_originals(tmp_path,
        dict(candidate_id='legacy', objects={}, context={}), [], spec={},
        job=dict(role='A', step=2))


@pytest.mark.parametrize('mutation', [
    'empty', 'duplicate', 'unavailable', 'available', 'omitted', 'boolean_count',
    'extra_field', 'source_nodes',
])
def test_restored_stopped_envelope_cannot_bypass_exact_source_verification(
        stopped_delivery, monkeypatch, mutation):
    root, job, _, item, refs, resolved = stopped_delivery
    value = dict(items=[copy.deepcopy(item)], omitted_count=0, source_nodes=[])
    if mutation == 'empty':
        value['items'] = []
    elif mutation == 'duplicate':
        value['items'].append(copy.deepcopy(item))
    elif mutation in {'unavailable', 'available'}:
        value['items'][0]['status'] = mutation
    elif mutation == 'omitted':
        value['omitted_count'] = 1
    elif mutation == 'boolean_count':
        value['omitted_count'] = False
    elif mutation == 'extra_field':
        value['capabilities'] = []
    else:
        value['source_nodes'] = [dict(step=1, seal_ref='other')]
    c.write(resolved, value)
    monkeypatch.setattr(delivery, 'validate_sources', lambda *args, **kwargs:
        pytest.fail('Malformed stopped envelopes must fail before source acceptance'))
    with pytest.raises(ValueError, match='envelope differs from its frozen stopped original'):
        delivery.selected_sources(root, refs, item['candidate_id'], job=job)
