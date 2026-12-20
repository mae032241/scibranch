"""Owner snapshots preserve opaque bytes without widening scientific task cuts."""
import copy
from pathlib import Path
import shutil

import pytest

from execution_fixtures import execution_registry, remote_registry

from scidiscovery.archive_io import ArchiveError
from scidiscovery.research_loop import accepted_budget, contracts as c, fork_service, fork_sources, originals
from test_fork_source import completed_source
from test_fork_declared_controls import declared_control
from test_native_execution_inputs import chain


def _write(root, path, raw):
    actual = root / path
    actual.parent.mkdir(parents=True, exist_ok=True)
    actual.write_bytes(raw)
    return dict(path=path, size_bytes=len(raw))


def _copy(root, child):
    plan = fork_sources.inspect_source(root, 2)
    assert plan['blocked_reasons'] == []
    before = copy.deepcopy(plan['entries'])
    fork_sources.copy_source(plan, child / originals.FORK_DIRECTORY)
    assert plan['entries'] == before
    return plan, originals.selected_source(child)


def _copy_closure(root, closure, child):
    """Keep explicit fixture roots alongside the production owner snapshot."""
    plan = fork_sources.inspect_source(root, 2)
    assert plan['blocked_reasons'] == []
    entries = {fork_sources._key(row['origin_identity'], row['path'], row): row for row in plan['entries']}
    entries.update(closure.entries)
    plan['entries'] = list(entries.values())
    plan['source_paths'].update(closure.paths)
    plan['origins'].update(closure.origins)
    plan['native_records'].update(closure.records)
    before = copy.deepcopy(plan['entries'])
    fork_sources.copy_source(plan, child / originals.FORK_DIRECTORY)
    assert plan['entries'] == before
    fork_sources.validate_manifest(child, full=True)
    return originals.selected_source(child)


def test_arbitrary_adapter_record_and_opaque_json_survive_parent_removal(tmp_path, declared_control):
    row = declared_control
    root = row['root']
    child = tmp_path / 'child'
    plan, source = _copy(root, child)
    path = row['opaque'].relative_to(root).as_posix()
    assert next(item for item in plan['entries'] if item['path'] == path)['visibility'] == 'host_proof'
    assert not any(item['path'].startswith('native-homes/') for item in plan['entries'])
    row['opaque'].unlink()
    assert originals.resolve_ref(source, dict(path=path)).read_bytes() == row['raw']
    fork_sources.validate_manifest(child, full=True)


def test_private_future_output_is_retained_but_not_in_scientific_index(tmp_path):
    root = completed_source(tmp_path)
    future = _write(root, 'project/nodes/999/future.json', b'future evidence')
    draft = _write(root, 'native-evidence/002/result.pending.json', b'{"summary":"unfinished"}\n')
    plan, source = _copy(root, tmp_path / 'child')
    paths = {row['path'] for row in source.entries}
    assert future['path'] not in paths
    assert 'native-evidence/002/science-output.json' not in paths
    assert 'native-evidence/001/science-output.json' in paths
    assert future['path'] not in {row['path'] for row in plan['entries']}
    assert draft['path'] not in paths
    assert next(row for row in plan['entries'] if row['path'] == draft['path'])['visibility'] == 'private_snapshot'
    assert originals.resolve_ref(source, draft).read_bytes() == (root / draft['path']).read_bytes()
    assert [row['step'] for row in plan['prefix_entries']] == [1]
    assert source.step == 2


@pytest.mark.parametrize('damage', ['missing', 'size_changed'])
def test_missing_or_changed_explicit_input_still_fails_closed(tmp_path, damage):
    root = completed_source(tmp_path)
    job = c.read_job(root / 'jobs/002.json')
    binding = job['global_materials'][0]
    selected = originals.resolve_ref(originals.node(root, 2), binding)
    logical = dict(path='project/nodes/002/' + binding['path'],
        size_bytes=binding['size_bytes'])
    _, inherited = _copy(root, tmp_path / 'child')
    assert originals.resolve_ref(inherited, logical) == selected
    assert selected.stat().st_size == binding['size_bytes']
    if damage == 'missing':
        selected.unlink()
    else:
        selected.chmod(0o600)
        with selected.open('ab') as stream:stream.write(b'\nchanged declared original\n')
        assert selected.stat().st_size != binding['size_bytes']
    # Fork inspection retains scientific locators without reopening bodies.
    # The actual selected-input consumer enforces presence and declared size;
    # arbitrary equal-size public edits are not a frozen content identity.
    with pytest.raises((OSError, ValueError)):
        originals.resolve_ref(inherited, logical)


def test_unknown_owner_is_explicit_gap_and_native_home_is_excluded(tmp_path):
    root = completed_source(tmp_path)
    _write(root, 'native-homes/001/secret', b'never retain native credentials')
    _write(root, 'undeclared-store/original', b'unknown owning namespace')
    plan = fork_sources.inspect_source(root, 2)
    assert plan['blocked_reasons'] == []
    assert not any(row['path'].startswith(('native-homes/', 'undeclared-store/')) for row in plan['entries'])
    fork_sources.copy_source(plan, tmp_path / 'child')
    # Unknown effects on a real accepted attempt still block, unlike an
    # arbitrary unaccepted directory that has no lifecycle authority.
    outcome = root / 'native-evidence/002/native-outcome.json'
    value = c.read(outcome)
    c.write(outcome, dict(value, native_started=True, returncode=None, cleanup='unknown'))
    reasons = fork_sources._parent_state(root, head=accepted_budget.read(root))
    assert any(row['code'] == 'unknown_native_effect' for row in reasons)
    with pytest.raises(ValueError, match='unresolved original effects'):
        fork_sources.copy_source(dict(plan, blocked_reasons=reasons), tmp_path / 'blocked-child')


@pytest.mark.parametrize('locator', ['missing', 'reused'])
def test_explicit_old_locator_resolves_same_origin_archive_without_discovering_sources(tmp_path, locator):
    root = completed_source(tmp_path)
    raw = b'old prepared bytes'
    old = _write(root, 'host-recovery/custom/prepared.bin', raw)
    from scidiscovery.research_loop import history
    current = root / old['path']
    current.chmod(0o400)
    archive = _write(root, 'host-recovery/custom/stopped-original.bin', raw)
    (root / archive['path']).chmod(0o400)
    archived = history._managed_proof(root, root / archive['path'], old)
    receipt_path = 'host-recovery/custom/retained-original.json'
    c.write(root / receipt_path, dict(original=old, archive=archived))
    receipt = originals.original_ref(originals.node(root, 2), receipt_path)
    if locator == 'missing':
        current.unlink()
    else:
        current.chmod(0o600)
        current.write_bytes(b'new bytes at the old locator')
    child = tmp_path / 'child'
    closure = fork_sources._Closure()
    owner = originals.node(root, 2)
    closure.control_proof(owner, archived)
    closure.control_proof(owner, receipt)
    source = _copy_closure(root, closure, child)
    shutil.rmtree(root)
    # This explicitly retained host receipt tests offline identity resolution;
    # it claims neither a valid live managed call nor scientific qualification.
    frozen = c.read(originals.resolve_ref(source, receipt))
    assert frozen == dict(original=old, archive=archived)
    assert originals.resolve_ref(source, frozen['archive']).read_bytes() == raw
    assert old['path'] not in {row['path'] for row in source.entries}
    with pytest.raises(ValueError):
        originals.resolve_ref(source, frozen['original'])
    with pytest.raises(ValueError):
        originals.resolve_ref(source, dict(archived, size_bytes=archived['size_bytes'] + 1))
    with pytest.raises(ValueError):
        originals.resolve_ref(source, dict(path='host-recovery/custom/absent.bin'))
    retained = originals.resolve_ref(source, archived)
    retained.chmod(0o600)
    retained.write_bytes(b'tampered archived original')
    with pytest.raises(ValueError, match='size changed'):
        originals.resolve_ref(source, archived)


def test_archived_fallback_cannot_hide_tampering_of_exact_locator_version(tmp_path):
    root = completed_source(tmp_path)
    proof = _write(root, 'host-recovery/custom/prepared.bin', b'exact accepted bytes')
    archive = _write(root, 'host-history/objects/accepted-original', b'exact accepted bytes')
    (root / proof['path']).chmod(0o400)
    (root / archive['path']).chmod(0o400)
    closure = fork_sources._Closure()
    owner = originals.node(root, 2)
    closure.reference(owner, proof['path'], proof=proof)
    closure.reference(owner, archive['path'], proof=archive)
    source = _copy_closure(root, closure, tmp_path / 'child')
    retained = originals.resolve_ref(source, proof)
    retained.chmod(0o600)
    retained.write_bytes(b'damaged exact locator version')
    with pytest.raises(ValueError, match='size changed'):
        originals.resolve_ref(source, proof)


def test_declared_in_instance_host_key_is_excluded_and_undeclared_key_remains_gap(tmp_path):
    from scidiscovery.research_loop import execution_authority
    root = completed_source(tmp_path)
    key = root / 'private-operator-key'
    key.write_bytes(b'x' * 32)
    key.chmod(0o600)
    (root / 'execution-authority').mkdir(exist_ok=True)
    # Bind against a fixture host contract; no execution grant or signature
    # verification is inferred from copying these records.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(execution_authority, 'host_contract', lambda _: dict(version=1))
        execution_authority.bind_secret(root, b'x' * 32, source=key)
    plan = fork_sources.inspect_source(root, 2)
    assert plan['blocked_reasons'] == []
    assert not any(row['path'] in {'private-operator-key', 'execution-authority/host-key-source.json'}
        for row in plan['entries'])
    _write(root, 'undeclared-operator-key', b'y' * 32)
    changed = fork_sources.inspect_source(root, 2)
    assert changed['blocked_reasons'] == []
    assert not any(row['path'] == 'undeclared-operator-key' for row in changed['entries'])


def test_candidate_registration_control_survives_fork_and_parent_removal(tmp_path):
    from scidiscovery.research_loop import generic_results, history
    root=completed_source(tmp_path)
    path=root/'host-recovery/custom/candidate-registration.json'
    declaration=dict(artifact='artifacts/model.bin',label='Explicit retained candidate')
    row=dict(call_id='registered-call',scope=dict(step=1))
    document=dict(version=1,sequence=1,call_id=row['call_id'],scope=row['scope'],declaration=declaration)
    c.write(path,document)
    path.chmod(0o400)
    proof=history._managed_proof(root,path,dict(path=str(path),size_bytes=path.stat().st_size))
    row['candidate_registrations']=[dict(sequence=1,declaration=declaration,proof=proof)]
    closure=fork_sources._Closure()
    closure.call(originals.node(root,2),row)
    source=_copy_closure(root,closure,tmp_path/'child')
    shutil.rmtree(root)
    retained=originals.resolve_ref(source,proof)
    assert c.read(retained)==document
    generic_results.validate_registration(c.read(retained),row,row['candidate_registrations'][0])


def _managed_delivery_copy(tmp_path, monkeypatch, *, registered=False):
    """Transport real control proofs; keep the selected artifact a direct original."""
    from scidiscovery.research_loop import budget, delivery, experiments, generic_results, history, protocol
    from test_fork_runtime import prepared
    root = completed_source(tmp_path)
    declaration = dict(artifact='artifacts/model.bin', label='Exact selected model')
    result = dict(status='available', candidates=[] if registered else [declaration],
        outputs=[dict(path=declaration['artifact'])], metrics=[])
    row = dict(call_id='managed-call', scope=dict(step=1), status='known_success',
        result_protocol=experiments.LOCAL_RESULT_PROTOCOL, execution=dict(result=result), originals=[])
    def control(name, value):
        path = root / ('host-recovery/custom/managed-call/' + name + '.json')
        c.write(path, value);path.chmod(0o400)
        return history._managed_proof(root, path, experiments.proof(path))
    row['accepted'] = control('accepted', dict(entry='main.py', cwd=str(root), snapshot_files=[]))
    row['completed'] = control('completed', dict(result=result))
    artifact = root / 'host-history/objects/managed-model.bin'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b'exact selected model bytes');artifact.chmod(0o400)
    row['outputs'] = [dict(history._managed_proof(root, artifact, experiments.proof(artifact)), name='model.bin')]
    if registered:
        document = dict(version=1, sequence=1, call_id=row['call_id'], scope=row['scope'], declaration=declaration)
        row['candidate_registrations'] = [dict(sequence=1, declaration=declaration,
            proof=control('registrations/000001', document))]
    closure = fork_sources._Closure()
    source = originals.node(root, 2)
    for proof in [row['accepted'], row['completed'],
            *[item['proof'] for item in row.get('candidate_registrations', [])]]:
        closure.control_proof(source, proof)
    closure.science_ref(source, row['outputs'][0])
    child = tmp_path / 'child'
    preparation = tmp_path / 'delivery-preparation'
    preparation.mkdir()
    prepared(preparation, storage=child)
    inherited = _copy_closure(root, closure, child)
    reference = dict(path='source.json', size_bytes=1)
    seal = dict(raw_ref=reference, observations={})
    fact = dict(binding=dict(source_ref=reference), contexts=[], managed_calls=[row],
        candidates=generic_results.candidates([row]))
    candidate_id = fact['candidates'][0]['id']
    spec = dict(inputs=[], source_roots=[], config={}, target={}, capabilities=[])
    monkeypatch.setattr(protocol, 'require_current', lambda _: None)
    monkeypatch.setattr(budget, 'snapshot', lambda _: dict(seconds_remaining=100))
    monkeypatch.setattr(budget, 'closeout_state', lambda _: dict(begin=None))
    monkeypatch.setattr(budget, 'final_a_barrier', lambda _: None)
    monkeypatch.setattr(delivery, '_settings', lambda *args: dict(delivery_policy=dict(cleanup_seconds=5),
        history_observer=dict(contract_version=2), storage_policy=None))
    monkeypatch.setattr(delivery, '_adapter', lambda *args, **kwargs: spec)
    monkeypatch.setattr(history, '_source', lambda *args: ({}, None, seal, 'exact-seal'))
    monkeypatch.setattr(history, 'read_observation', lambda *args: fact)
    receipts = [dict(step=1, seal_ref='exact-seal')]
    return child, root, inherited, row, candidate_id, receipts


@pytest.mark.parametrize('registered', [False, True])
def test_inherited_managed_candidate_freezes_exact_copied_controls(tmp_path, monkeypatch, registered):
    from scidiscovery.research_loop import delivery
    child, root, inherited, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=registered)
    completed = originals.resolve_ref(inherited, dict(path=row['completed']['snapshot'],
        size_bytes=row['completed']['size_bytes'], file_stat=row['completed']['file_stat']))
    assert completed.stat().st_ino != row['completed']['file_stat'][1]
    # The controls remain usable after their parent originals disappear.
    for proof in [row['accepted'], row['completed'],
            *[item['proof'] for item in row.get('candidate_registrations', [])]]:
        (root / proof['snapshot']).unlink()
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    item = refs['items'][0]
    assert item['status'] == 'audit_pending' and item['ledger']['path'] == str(completed)
    assert (item.get('registration') is not None) is registered
    assert item['objects']['artifact']['path'] == str(root / row['outputs'][0]['snapshot'])
    assert delivery.validate_sources(child, refs) == refs
    # Another equal-sized object cannot replace the selected candidate's slot.
    changed = copy.deepcopy(refs)
    other = child / 'different-model.bin'
    other.write_bytes(b'x' * item['objects']['artifact']['size_bytes'])
    changed['items'][0]['objects']['artifact']['path'] = str(other)
    with pytest.raises(ValueError, match='exact inherited candidate'):
        delivery.validate_sources(child, changed)


@pytest.mark.parametrize('which', ['accepted', 'completed', 'registration', 'artifact'])
def test_inherited_managed_selected_original_tampering_fails_closed(tmp_path, monkeypatch, which):
    from scidiscovery.research_loop import delivery
    child, _, inherited, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=True)
    proof = (row['candidate_registrations'][0]['proof'] if which == 'registration'
        else row['outputs'][0] if which == 'artifact' else row[which])
    selected = originals.resolve_ref(inherited, dict(path=proof['snapshot'],
        size_bytes=proof['size_bytes'], file_stat=proof['file_stat']))
    raw = selected.read_bytes()
    selected.chmod(0o600)
    selected.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    expected = 'identity changed' if which == 'artifact' else 'content changed'
    with pytest.raises(ValueError, match=expected):
        freeze(child, receipts, candidate_id=candidate_id)


@pytest.mark.process_e2e
def test_inherited_managed_code_uses_child_git_after_parent_controls_and_git_removal(
        tmp_path, capsys, monkeypatch, execution_registry):
    from scidiscovery.research_loop import candidate_refs, code_versions, controller, delivery, history
    from test_cli_end_to_end_continuity import _registered_nomination_original
    from test_fork_execution import remove_parent_controls
    from test_history_handoff import finish
    root, work, _, canonical = _registered_nomination_original(
        tmp_path, capsys, monkeypatch, generation='current', reference='exact')
    original_code = (work / 'code/baseline.py').read_bytes()
    finish(root, 2, 'A', [1], action='continue_w')
    with controller._writer(root):pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=30, max_steps=2)
    preview = fork_service.preview(root, 2, child, budget=limits)
    fork_service.create(root, 2, child, budget=limits, expected_preview_id=preview['preview_id'],
        operation_id='inherited-managed-code')
    owner = originals.node(child, 1)
    candidate_id = candidate_refs.origin_candidate(owner.origin_identity, canonical)
    receipts = [dict(step=1, seal_ref=history.source_seal_ref(owner))]
    settings = c.settings(child)
    monkeypatch.setattr(delivery, '_settings', lambda *args: dict(settings,
        delivery_policy=dict(cleanup_seconds=5)))
    monkeypatch.setattr(delivery, '_adapter', lambda *args, **kwargs:
        dict(inputs=[], source_roots=[], config={}, target={}, capabilities=[]))
    remove_parent_controls(root, child)
    shutil.rmtree(root / 'host-runtime/code-versions/repository.git')
    (work / 'code/baseline.py').write_bytes(b'changed parent draft')
    refs = delivery.freeze_sources(child, receipts, candidate_id=candidate_id)
    assert len(refs['items']) == 1 and refs['items'][0]['status'] == 'audit_pending'
    assert delivery.validate_sources(child, refs) == refs
    selected = delivery._selected_code(child, refs['items'][0]['context'], materialize=True)
    try:
        assert selected['root'] == child
        assert selected['source']['path'].startswith(str(child / 'host-runtime/code-versions/exports'))
        assert Path(selected['source']['path']).read_bytes() == original_code
    finally:
        code_versions.cleanup_export(child, step=selected['step'], call_id=selected['call_id'])


@pytest.mark.process_e2e
def test_inherited_managed_code_leaf_phase_and_call_succeed_and_cleanup_export(
        tmp_path, capsys, monkeypatch, execution_registry):
    import sys
    from scidiscovery.research_loop import host_clock
    from scidiscovery.research_loop import candidate_refs, controller, delivery, history
    from test_cli_end_to_end_continuity import _registered_nomination_original
    from test_fork_execution import remove_parent_controls
    from test_history_handoff import finish
    root, work, _, canonical = _registered_nomination_original(
        tmp_path, capsys, monkeypatch, generation='current', reference='exact')
    original_code = (work / 'code/baseline.py').read_bytes()
    finish(root, 2, 'A', [1], action='continue_w')
    with controller._writer(root):pass
    child = (tmp_path / 'child').resolve()
    limits = dict(max_tokens=1000, max_seconds=30, max_steps=2)
    preview = fork_service.preview(root, 2, child, budget=limits)
    fork_service.create(root, 2, child, budget=limits, expected_preview_id=preview['preview_id'],
        operation_id='inherited-managed-code-call')
    owner = originals.node(child, 1)
    candidate_id = candidate_refs.origin_candidate(owner.origin_identity, canonical)
    receipts = [dict(step=1, seal_ref=history.source_seal_ref(owner))]
    adapter = tmp_path / 'smoke_adapter.py'
    adapter.write_text(
        'import json, pathlib, sys\n'
        'req = json.load(sys.stdin)\n'
        'label = ("inputs/" + req["context"]["source_code_version"]["entry"]\n'
        '    if req["context"].get("kind") == "managed_local_result" else "source.py")\n'
        'code_path = pathlib.Path(req["object_refs"][label]["path"])\n'
        'assert str(code_path).startswith(req["config"]["expected_prefix"])\n'
        'assert code_path.read_bytes().hex() == req["config"]["expected_bytes_hex"]\n'
        'print(json.dumps(dict(status="ok", operation_id=req["operation_id"],\n'
        '    candidate_id=req["candidate_id"], artifact_ref=req["artifact_ref"],\n'
        '    note="verified inherited code export")))\n',
        encoding='utf-8')
    spec = dict(adapter=str(adapter), launcher_argv=[sys.executable], inputs=[], source_roots=[],
        config=dict(expected_prefix=str(child / 'host-runtime/code-versions/exports'),
            expected_bytes_hex=original_code.hex()),
        target={}, capabilities=['smoke'])
    settings = c.settings(child)
    monkeypatch.setattr(delivery, '_settings', lambda *args: dict(settings,
        delivery_policy=dict(cleanup_seconds=5)))
    monkeypatch.setattr(delivery, '_adapter', lambda *args, **kwargs: spec)
    remove_parent_controls(root, child)
    shutil.rmtree(root / 'host-runtime/code-versions/repository.git')
    (work / 'code/baseline.py').write_bytes(b'changed parent draft')
    refs = delivery.freeze_sources(child, receipts, candidate_id=candidate_id)
    item = refs['items'][0]
    assert item['status'] == 'audit_pending'
    label = ('inputs/' + item['context']['source_code_version']['entry']
        if item['context'].get('kind') == 'managed_local_result' else 'source.py')
    stage = tmp_path / 'direct-stage'; stage.mkdir()
    request = dict(delivery._staged(child, spec, item, 'op-direct-fallback', stage),
        phase='smoke', deadline_boottime=host_clock.boottime() + 10)
    export_path = Path(request['object_refs'][label]['path'])
    assert export_path.is_file() and export_path.read_bytes() == original_code
    direct_reply = delivery._call(spec, request, 10)
    assert direct_reply is not None and direct_reply['status'] == 'ok', direct_reply
    assert not export_path.exists()
    monkeypatch.chdir(child.parent)
    relative_child = Path(child.name)
    copied = originals.copied_control(relative_child, Path(item['context']['accepted']['path']))
    assert copied is not None and copied[0].origin_identity == owner.origin_identity
    assert delivery._selected_code(relative_child, item['context'])['root'] == child
    leaf_reply = delivery.leaf_phase(relative_child, item, 'op-relative-leaf', 'smoke', 10)
    assert leaf_reply['status'] == 'ok' and leaf_reply['cleanup_confirmed'] is True, leaf_reply
    assert not export_path.exists()


@pytest.mark.process_e2e
def test_inherited_execution_observation_tampering_fails_closed(
        tmp_path, capsys, monkeypatch, execution_registry):
    from scidiscovery.research_loop import candidate_refs, controller, delivery, history
    from test_cli_end_to_end_continuity import _registered_nomination_original
    from test_fork_execution import remove_parent_controls
    from test_history_handoff import finish
    root, _, _, canonical = _registered_nomination_original(
        tmp_path, capsys, monkeypatch, generation='current', reference='exact')
    finish(root, 2, 'A', [1], action='continue_w')
    with controller._writer(root):pass
    child = (tmp_path / 'child').resolve()
    limits = dict(max_tokens=1000, max_seconds=30, max_steps=2)
    preview = fork_service.preview(root, 2, child, budget=limits)
    fork_service.create(root, 2, child, budget=limits, expected_preview_id=preview['preview_id'],
        operation_id='inherited-observation-tamper')
    owner = originals.node(child, 1)
    candidate_id = candidate_refs.origin_candidate(owner.origin_identity, canonical)
    receipts = [dict(step=1, seal_ref=history.source_seal_ref(owner))]
    settings = c.settings(child)
    monkeypatch.setattr(delivery, '_settings', lambda *args: dict(settings,
        delivery_policy=dict(cleanup_seconds=5)))
    monkeypatch.setattr(delivery, '_adapter', lambda *args, **kwargs:
        dict(inputs=[], source_roots=[], config={}, target={}, capabilities=[]))
    remove_parent_controls(root, child)
    shutil.rmtree(root / 'host-runtime/code-versions/repository.git')
    refs = delivery.freeze_sources(child, receipts, candidate_id=candidate_id)
    item = refs['items'][0]
    assert delivery._selected_code(child, item['context'])['root'] == child
    manifest = originals._manifest(child)
    entry = next(row for row in manifest['entries']
        if row['visibility'] == 'host_proof' and row['path'].endswith('/execution-observation.json'))
    assert 'content_sha256' in entry
    copied = child / originals.FORK_DIRECTORY / entry['storage_path']
    raw = copied.read_bytes()
    copied.chmod(0o600)
    copied.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    assert copied.stat().st_size == entry['size_bytes']
    with pytest.raises(ValueError, match='content changed'):
        fork_sources.validate_manifest(child, full=True)
    with pytest.raises(ValueError, match='content changed'):
        delivery._selected_code(child, item['context'])


def test_inherited_host_proof_without_content_sha256_does_not_bypass_file_stat(tmp_path, monkeypatch):
    from scidiscovery.research_loop import delivery
    child, _, inherited, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=False)
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    assert delivery.validate_sources(child, refs) == refs
    manifest_path = child / originals.MANIFEST
    original_manifest = c.read(manifest_path)
    assert 'host_proof_digest_version' not in original_manifest
    manifest = copy.deepcopy(original_manifest)
    removed = False
    for entry in manifest['entries']:
        if entry['path'] == row['completed']['snapshot']:
            assert originals.requires_host_proof_digest(entry)
            assert 'content_sha256' in entry
            entry.pop('content_sha256')
            removed = True
    assert removed
    manifest_path.chmod(0o600)
    c.write(manifest_path, manifest)
    with pytest.raises(ValueError, match='lost its content digest'):
        originals._snapshot(manifest)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=False)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=True)
    with pytest.raises(ValueError, match='lost its content digest'):
        delivery.validate_sources(child, refs)
    with pytest.raises(ValueError, match='lost its content digest'):
        freeze(child, receipts, candidate_id=candidate_id)
    for bad_digest in (None, '', 'not-a-digest', 'A' * 64, 'a' * 63):
        bad_manifest = copy.deepcopy(manifest)
        for entry in bad_manifest['entries']:
            if entry['path'] == row['completed']['snapshot']:
                entry['content_sha256'] = bad_digest
        with pytest.raises(ValueError, match='lost its content digest'):
            originals._snapshot(bad_manifest)
        with pytest.raises(ValueError, match='lost its content digest'):
            fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_manifest, full=False)
    corrupt_manifest = copy.deepcopy(original_manifest)
    for entry in corrupt_manifest['entries']:
        if entry['path'] == row['completed']['snapshot']:
            entry['content_sha256'] = 'not-a-digest'
    manifest_path.chmod(0o600)
    c.write(manifest_path, corrupt_manifest)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=False)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=True)
    with pytest.raises(ValueError, match='lost its content digest'):
        delivery.validate_sources(child, refs)
    with pytest.raises(ValueError, match='lost its content digest'):
        freeze(child, receipts, candidate_id=candidate_id)
    # Stripping every required host_proof digest also fails closed: no legacy no-digest manifest is accepted.
    all_stripped = copy.deepcopy(original_manifest)
    stripped_count = 0
    for entry in all_stripped['entries']:
        if originals.requires_host_proof_digest(entry):
            entry.pop('content_sha256')
            stripped_count += 1
    assert stripped_count >= 2
    manifest_path.chmod(0o600)
    c.write(manifest_path, all_stripped)
    with pytest.raises(ValueError, match='lost its content digest'):
        originals._snapshot(all_stripped)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=False)
    with pytest.raises(ValueError, match='lost its content digest'):
        fork_sources.validate_manifest(child, full=True)
    with pytest.raises(ValueError, match='lost its content digest'):
        delivery.validate_sources(child, refs)
    with pytest.raises(ValueError, match='lost its content digest'):
        freeze(child, receipts, candidate_id=candidate_id)
    # A malformed optional content_sha256 on a non-required entry also fails closed.
    bad_optional = copy.deepcopy(original_manifest)
    for entry in bad_optional['entries']:
        if entry['path'] == 'settings.json':
            entry['content_sha256'] = 'not-a-hex-digest'
    with pytest.raises(ValueError, match='malformed'):
        originals._snapshot(bad_optional)
    with pytest.raises(ValueError, match='malformed'):
        fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_optional, full=False)
    # Defense-in-depth in delivery: even a snapshotless inherited handle fails closed without a digest.
    snapshotless = originals.NodeSource(
        inherited.origin_identity, 1, inherited.original_root, inherited.storage_root,
        entries=tuple(item for item in manifest['entries'] if item.get('visibility') != 'private_snapshot'),
        native_record=inherited.native_record, snapshot=None)
    monkeypatch.setattr(originals, 'node', lambda _root, _step: snapshotless)
    with pytest.raises(ValueError, match='changed before freezing'):
        freeze(child, receipts, candidate_id=candidate_id)


def test_fork_pause_before_first_local_step_seals_returns_inherited_summary(tmp_path):
    from scidiscovery.research_loop import controller, execution, handoff_state
    from test_history_handoff import finish
    from test_worker_led_strategy import instance
    parent = instance(tmp_path / 'source', strategy=3)
    finish(parent, 1, 'W', [], stage_intent='handoff', text='Inherited worker summary before pause.')
    c.build_job(parent, 2, 'W', [1])
    with controller._writer(parent):pass
    child = tmp_path / 'child'
    limits = dict(max_tokens=1000, max_seconds=60, max_steps=3)
    preview = fork_service.preview(parent, 2, child, budget=limits)
    assert preview['status'] == 'fork_preview_ready', preview
    fork_service.create(parent, 2, child, budget=limits,
        expected_preview_id=preview['preview_id'], operation_id='pause-before-local-seal')
    assert (child / 'pause.request').exists()
    assert not (child / 'jobs/001.json').exists()
    expected = handoff_state.read_sealed(child, 1)
    result = controller.run(child)
    assert result['status'] == 'paused', result
    assert result['completed_steps'] == 1 and result['last_step'] == 1
    assert result['role'] == 'W' and result['next_role'] == 'W'
    assert result['summary'] == c.result_summary(expected)
    assert result['limitations'] == expected['limitations']
    assert result['scientific_output_path'] == str(execution.raw(child, 1))
    assert 'control_outcome' not in result and 'final_overrun' not in result


def test_unified_fork_manifest_rejects_host_proof_digest_version_before_caching(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import handoff_state
    root = completed_source(tmp_path)
    child = tmp_path / 'child'
    _copy(root, child)
    manifest_path = child / originals.MANIFEST
    valid = c.read(manifest_path)
    assert 'host_proof_digest_version' not in valid
    for marker in (1, 2, 3, True, 2.0, '2', None):
        bad_manifest = dict(valid, host_proof_digest_version=marker)
        manifest_path.chmod(0o600)
        c.write(manifest_path, bad_manifest)
        state = SimpleNamespace(fork_manifest=None, fork_prefix={})
        monkeypatch.setattr(handoff_state, 'current', lambda _root, _state=state: _state)
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            originals._manifest(child)
        assert state.fork_manifest is None
        assert state.fork_prefix == {}
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            originals._snapshot(bad_manifest)
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            fork_sources.validate_manifest(child, full=False)
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            fork_sources.validate_manifest(child, full=True)
        with pytest.raises(ValueError, match='Fork manifest identity changed'):
            fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_manifest, full=False)
    manifest_path.chmod(0o600)
    c.write(manifest_path, valid)
    state = SimpleNamespace(fork_manifest=None, fork_prefix={})
    monkeypatch.setattr(handoff_state, 'current', lambda _root, _state=state: _state)
    loaded = originals._manifest(child)
    assert loaded == valid and state.fork_manifest == valid
    assert fork_sources.validate_manifest(child, full=True) == valid


def test_copied_host_proof_equal_size_tampering_fails_closed_with_sha256_mismatch(tmp_path, monkeypatch):
    from scidiscovery.research_loop import delivery
    child, root, inherited, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=True)
    for proof in [row['accepted'], row['completed'],
            *[item['proof'] for item in row.get('candidate_registrations', [])]]:
        (root / proof['snapshot']).unlink()
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    assert delivery.validate_sources(child, refs) == refs
    copied = Path(refs['items'][0]['ledger']['path'])
    assert copied.is_relative_to(child / originals.FORK_DIRECTORY / 'inherited')
    raw = copied.read_bytes()
    copied.chmod(0o600)
    copied.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    assert copied.stat().st_size == row['completed']['size_bytes']
    with pytest.raises(ValueError, match='content changed'):
        originals.resolve_ref(inherited, dict(path=row['completed']['snapshot']))
    with pytest.raises(ValueError, match='content changed'):
        fork_sources.validate_manifest(child, full=True)
    with pytest.raises(ValueError, match='content changed'):
        delivery.validate_sources(child, refs)
    with pytest.raises(ValueError, match='content changed'):
        freeze(child, receipts, candidate_id=candidate_id)


def test_external_scientific_original_keeps_file_stat_while_native_jsonl_has_no_digest(tmp_path, monkeypatch):
    from scidiscovery.research_loop import delivery
    native_workspace = tmp_path / 'native-src'
    native_workspace.mkdir()
    root = completed_source(native_workspace)
    native_bytes = b'{"event":"native_failure"}\n'
    _write(root, 'native-evidence/001/native.jsonl', native_bytes)
    closure = fork_sources._Closure()
    closure.add(originals.node(root, 1), 'native-evidence/001/native.jsonl', visibility='host_proof')
    native_child = tmp_path / 'native-child'
    source = _copy_closure(root, closure, native_child)
    manifest = originals._manifest(native_child)
    assert 'host_proof_digest_version' not in manifest
    native_entry = next(item for item in manifest['entries']
        if item['path'] == 'native-evidence/001/native.jsonl')
    assert native_entry['visibility'] == 'host_proof'
    assert not originals.requires_host_proof_digest(native_entry)
    assert 'content_sha256' not in native_entry
    for entry in manifest['entries']:
        if originals.requires_host_proof_digest(entry):
            assert originals._valid_content_sha256(entry.get('content_sha256'))
        elif entry['path'] in {'settings.json', 'settings-identity.json', 'native-evidence/001/native.jsonl'}:
            assert 'content_sha256' not in entry
    (root / 'native-evidence/001/native.jsonl').unlink()
    assert originals.resolve_ref(source, dict(path='native-evidence/001/native.jsonl')).read_bytes() == native_bytes
    fork_sources.validate_manifest(native_child, full=True)

    sci_workspace = tmp_path / 'sci-src'
    sci_workspace.mkdir()
    child, sci_root, inherited, row, candidate_id, receipts = _managed_delivery_copy(
        sci_workspace, monkeypatch, registered=False)
    for proof in (row['accepted'], row['completed']):
        (sci_root / proof['snapshot']).unlink()
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    assert delivery.validate_sources(child, refs) == refs
    sci_manifest = originals._manifest(child)
    artifact_proof = row['outputs'][0]
    artifact_entry = next(item for item in sci_manifest['entries']
        if item['path'] == artifact_proof['snapshot'])
    assert artifact_entry['visibility'] == 'historical_science'
    assert 'content_sha256' not in artifact_entry
    artifact_path = sci_root / artifact_proof['snapshot']
    raw = artifact_path.read_bytes()
    replacement = artifact_path.with_name(artifact_path.name + '.tampered')
    replacement.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    replacement.chmod(0o400)
    replacement.replace(artifact_path)
    assert artifact_path.stat().st_size == artifact_proof['size_bytes']
    with pytest.raises(ValueError, match='Original file identity changed'):
        originals.resolve_ref(inherited, dict(path=artifact_proof['snapshot'],
            size_bytes=artifact_proof['size_bytes'], file_stat=artifact_proof['file_stat']))
    with pytest.raises(ValueError, match='Original file identity changed'):
        delivery.validate_sources(child, refs)
    with pytest.raises(ValueError, match='Original file identity changed'):
        freeze(child, receipts, candidate_id=candidate_id)


def test_copied_control_rejects_parent_traversal(tmp_path):
    root = completed_source(tmp_path)
    child = tmp_path / 'child'
    _copy(root, child)
    base = child / originals.FORK_DIRECTORY / 'inherited'
    assert originals.copied_control(child, child / 'settings.json') is None
    for bad in (
        base / '..' / 'manifest.json',
        base / 'origin' / '..' / 'settings.json',
        Path('host-runtime/fork/inherited/../manifest.json'),
    ):
        with pytest.raises(ValueError, match='parent traversal'):
            originals.copied_control(child, bad)


def test_copied_control_rejects_symlinks(tmp_path):
    root = completed_source(tmp_path)
    child = tmp_path / 'child'
    _copy(root, child)
    manifest = originals._manifest(child)
    entry = next(row for row in manifest['entries'] if row['path'] == 'jobs/002.json')
    copied = child / originals.FORK_DIRECTORY / entry['storage_path']
    resolved = originals.copied_control(child, copied)
    assert resolved is not None and resolved[1] == root / 'jobs/002.json'
    outside = child / 'outside-control-link.json'
    outside.symlink_to(copied)
    assert originals.copied_control(child, outside) is None
    key = originals.identity_key(entry['origin_identity'])
    unlisted = child / originals.FORK_DIRECTORY / 'inherited' / key / 'escape.json'
    unlisted.parent.chmod(0o700)
    unlisted.symlink_to(root / 'settings.json')
    with pytest.raises(ValueError, match='lost its original storage binding'):
        originals.copied_control(child, unlisted)
    copied.parent.chmod(0o700)
    copied.unlink()
    copied.symlink_to(root / 'jobs/002.json')
    with pytest.raises((OSError, ValueError, ArchiveError)):
        originals.copied_control(child, copied)


def test_three_generation_unlaunched_fork_prepares_from_copied_control_originals(tmp_path):
    from scidiscovery.research_loop import accepted_budget, controller, fork_runtime
    from test_fork_execution import remove_parent_controls
    from test_fork_runtime import high_source

    parent = high_source(tmp_path)
    limits = dict(max_tokens=100, max_seconds=20, max_steps=2)
    for generation, name in enumerate(('child', 'grandchild'), start=1):
        child = tmp_path / name
        head = accepted_budget.read(parent)
        assert head.current_job['status'] == 'prepared'
        assert head['prepared_count'] == 1 and head['dispatch_count'] == 0
        assert not (parent / 'native-evidence/200/native-intent.json').exists()
        preview = fork_service.preview(parent, 200, child, budget=limits)
        assert preview['status'] == 'fork_preview_ready', preview
        fork_service.create(parent, 200, child, budget=limits,
            expected_preview_id=preview['preview_id'],
            operation_id=f'copied-unlaunched-generation-{generation}')
        if generation == 1:
            manifest = fork_sources.validate_manifest(child, full=True)
            job_entry = next(row for row in manifest['entries'] if row['path'] == 'jobs/200.json')
            event_path = Path(job_entry['job_accept_ref']['path']).relative_to(parent).as_posix()
            event_entry = next(row for row in manifest['entries'] if row['path'] == event_path)
            copied_event = child / originals.FORK_DIRECTORY / event_entry['storage_path']
            saved = copied_event.read_bytes()
            changed = saved.replace(b'"kind":"job_accept"', b'"kind":"job_change"')
            assert changed != saved and len(changed) == len(saved)
            copied_event.chmod(0o600)
            copied_event.write_bytes(changed)
            try:
                with pytest.raises(ValueError, match='Retained control content changed'):
                    fork_sources.selected_task(child)
            finally:
                copied_event.write_bytes(saved)
                copied_event.chmod(0o400)
            missing_schema = copy.deepcopy(manifest)
            schema = c.task_paths(parent, 200)['result_schema'].relative_to(parent).as_posix()
            missing_schema['entries'] = [row for row in manifest['entries'] if row['path'] != schema]
            with pytest.raises(ValueError):
                fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, missing_schema, full=True)
        # Remove only the exact copied host controls. Scientific originals
        # stay at their declared direct locators through both fork hops.
        remove_parent_controls(parent, child)
        assert fork_runtime.bootstrap(child)['next_step'] == 200
        job = fork_runtime.build_selected_job(child, 200)
        assert fork_runtime.build_selected_job(child, 200) == job
        assert job['role'] == 'H' and job['step'] == 200
        assert accepted_budget.read(child)['prepared_count'] == 1
        assert accepted_budget.read(child)['dispatch_count'] == 0
        assert not (child / 'native-evidence/200/native-intent.json').exists()
        with controller._writer(child):
            pass
        parent = child


def test_candidate_event_replay_binds_equal_raw_ids_to_exact_snapshot_origin(tmp_path):
    from scidiscovery.research_loop import accepted_search, candidate_refs
    identities = [dict(goal_id=name, settings_ref=dict(path=str(tmp_path/name/'settings.json')))
        for name in ('parent-candidate', 'child-candidate')]
    rows = {}
    raw = 'same-candidate'
    canonical = [candidate_refs.origin_candidate(identity, raw) for identity in identities]
    for step, identity in enumerate(identities, 1):
        originals.accepted_candidate_rows(rows, {accepted_search.key('candidate', raw): dict(
            current=dict(origin_identity=identity, first_step=step, observation=dict(id=raw)))})
    assert set(rows) == {accepted_search.key('candidate', identity) for identity in canonical}
    for identity, candidate in zip(identities, canonical):
        mapping = originals.candidate_mapping_from_rows(rows, origin=identity)
        assert mapping[raw] == candidate
        assert all(mapping[item] == item for item in canonical)
    with pytest.raises(ValueError, match='ambiguous original instance identity'):
        originals.candidate_mapping_from_rows(rows)
    # A later event may retain an already projected original. Its raw spelling
    # still belongs only to that exact origin when projecting its own snapshot.
    originals.accepted_candidate_rows(rows, {accepted_search.key('candidate', canonical[0]): dict(
        current=dict(origin_identity=identities[0], first_step=1, observation=dict(id=canonical[0])))})
    assert originals.candidate_mapping_from_rows(rows, origin=identities[0])[raw] == canonical[0]
    assert originals.candidate_mapping_from_rows(rows, origin=identities[1])[raw] == canonical[1]


@pytest.mark.process_e2e
@pytest.mark.parametrize('same_raw_id', [False, True])
def test_three_generation_nonempty_candidate_fork_preserves_direct_scientific_original(tmp_path, same_raw_id):
    from scidiscovery.research_loop import (
        accepted_budget, accepted_prefix, accepted_search, candidate_refs, controller, fork_runtime, selection)
    from test_fork_consumer_recovery import accept_fixture_native
    from test_fork_execution import remove_parent_controls
    from test_submission_ledger_fault_windows import _seal_w_step

    public = tmp_path / 'candidate-public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Preserve exact candidate identities across fork generations.')
    observer = tmp_path / 'candidate-observer.py'
    observer.write_text(
        'import json,sys\n'
        'request=json.load(sys.stdin);step=request["step"]\n'+
        ('identity="candidate-1"\n' if same_raw_id else 'identity="candidate-"+str(step)\n')+
        'artifact="project/nodes/"+format(step,"03d")+"/artifacts/model.bin"\n'
        'candidate=dict(id=identity,label="Fixed candidate",implementation=None,\n'
        ' evaluation_key=None,metric=None,direction=None,status="ok",evidence=[artifact])\n'
        'candidates=[candidate]\n'+
        ('if step==2: candidates.append(dict(candidate,id="fresh-candidate"))\n' if same_raw_id else '')+
        'print(json.dumps(dict(candidates=candidates,\n'
        ' current_candidate=dict(candidate_id=identity,evidence=[artifact]),\n'
        ' actual_submission=dict(candidate_id=identity,artifact=artifact,evidence=[artifact]),\n'
        ' coverage=dict(status="partial",note="Synthetic observation; no scientific qualification."))))\n')
    root = tmp_path / 'candidate-parent'
    controller.prepare(root, objective, public, ['fixture-never-launch'],
        max_tokens=10000, max_seconds=120, max_steps=6, model='fixture', reasoning_effort='high',
        experiment_mode='external', search_policy=None,
        history_observer=dict(adapter=str(observer), config={}))
    job = c.build_job(root, 1, 'W', [])
    artifact = c.workspace(root, 1) / 'artifacts/model.bin'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b'parent-fixed-candidate')
    accept_fixture_native(root, job, c.host_record(c.workspace(root, 1)))
    _seal_w_step(root, 1, dict(scientific_result='Synthetic parent candidate observation.',
        limitations=['Engineering fixture only.'], stage_intent='handoff'))
    original = c.read(originals.source_record(originals.node(root, 1), 'breadth-snapshot.json'))
    assert original['current_candidate']['candidate_id'] == 'candidate-1'
    assert original['actual_submission']['candidate_id'] == 'candidate-1'
    parent_candidate = candidate_refs.origin_candidate(originals.node(root, 1).origin_identity, 'candidate-1')
    c.build_job(root, 2, 'W', [1])
    assert accepted_budget.read(root).current_job['status'] == 'prepared'
    assert not (root / 'native-evidence/002/native-intent.json').exists()
    with controller._writer(root):
        pass

    limits = dict(max_tokens=1000, max_seconds=60, max_steps=3)
    child = tmp_path / 'candidate-child'
    preview = fork_service.preview(root, 2, child, budget=limits)
    assert preview['status'] == 'fork_preview_ready', preview
    fork_service.create(root, 2, child, budget=limits,
        expected_preview_id=preview['preview_id'], operation_id='nonempty-parent-candidate')
    remove_parent_controls(root, child)
    fork_runtime.bootstrap(child)
    selected = fork_runtime.build_selected_job(child, 2)
    source = originals.node(child, 2)
    reference = selected['history']['breadth_snapshot']
    snapshot = c.read(originals.resolve_ref(originals.source_for_ref(source, reference), reference))
    assert snapshot['current_candidate']['candidate_id'] == parent_candidate
    assert snapshot['actual_submission']['candidate_id'] == parent_candidate
    assert accepted_budget.read(child).row(accepted_search.key('candidate', parent_candidate))['observation']['id'] == parent_candidate
    assert accepted_budget.read(child)['dispatch_count'] == 0
    assert not (child / 'native-evidence/002/native-intent.json').exists()

    child_artifact = c.workspace(child, 2) / 'artifacts/model.bin'
    child_artifact.parent.mkdir(parents=True, exist_ok=True)
    child_artifact.write_bytes(b'child-fixed-candidate')
    accept_fixture_native(child, selected, c.host_record(c.workspace(child, 2)))
    _seal_w_step(child, 2, dict(scientific_result='Synthetic child candidate observation.',
        limitations=['Engineering fixture only.'], stage_intent='handoff'))
    child_raw_id = 'candidate-1' if same_raw_id else 'candidate-2'
    child_candidate = candidate_refs.origin_candidate(originals.node(child, 2).origin_identity, child_raw_id)
    sealed = child / 'native-evidence/002/result-identity.json'
    sealed_bytes = sealed.read_bytes()
    c.seal_result(child, 2)
    assert sealed.read_bytes() == sealed_bytes
    child_source = originals.node(child, 2)
    child_seal = c.read(originals.source_record(child_source, 'result-identity.json'))
    observation = c.read(originals.resolve_ref(child_source, child_seal['observations']))
    assert observation['candidates'][0]['id'] == child_raw_id
    if same_raw_id:
        head = accepted_budget.read(child)
        assert head['search']['candidate_count'] == 3
        assert accepted_prefix.candidate(child, head['prefix'], 'candidate-1')['observation']['id'] == parent_candidate
        assert accepted_prefix.candidate(child, head['prefix'], 'W002-C001')['observation']['id'] == child_candidate
        assert accepted_prefix.candidate(child, head['prefix'], 'fresh-candidate')['observation']['id'] == 'fresh-candidate'
    c.build_job(child, 3, 'W', [2])
    assert not (child / 'native-evidence/003/native-intent.json').exists()
    with controller._writer(child):
        pass

    grandchild = tmp_path / 'candidate-grandchild'
    preview = fork_service.preview(child, 3, grandchild, budget=limits)
    assert preview['status'] == 'fork_preview_ready', preview
    fork_service.create(child, 3, grandchild, budget=limits,
        expected_preview_id=preview['preview_id'], operation_id='nonempty-child-candidate')
    remove_parent_controls(child, grandchild)
    fork_runtime.bootstrap(grandchild)
    selected = fork_runtime.build_selected_job(grandchild, 3)
    assert fork_runtime.build_selected_job(grandchild, 3) == selected
    source = originals.node(grandchild, 3)
    reference = selected['history']['breadth_snapshot']
    snapshot = c.read(originals.resolve_ref(originals.source_for_ref(source, reference), reference))
    assert snapshot['current_candidate']['candidate_id'] == child_candidate
    assert snapshot['actual_submission']['candidate_id'] == child_candidate
    head = accepted_budget.read(grandchild)
    expected_ids = [parent_candidate, child_candidate]
    if same_raw_id:
        expected_ids.append(candidate_refs.origin_candidate(child_source.origin_identity, 'fresh-candidate'))
    for identity in expected_ids:
        assert head.row(accepted_search.key('candidate', identity))['observation']['id'] == identity
    assert head['search']['candidate_count'] == len(expected_ids)
    projected = selection.accepted_project(head['search'], head.row,
        candidate_ids=expected_ids)
    assert {row['id'] for row in projected['candidate_facts']} == set(expected_ids)
    for public_id, identity in (('candidate-1', parent_candidate),
            ('W002-C001' if same_raw_id else 'candidate-2', child_candidate)):
        assert accepted_prefix.candidate(grandchild, head['prefix'], public_id)['observation']['id'] == identity
        assert candidate_refs.resolve_reference(grandchild, selected, public_id) == identity
    assert head['prepared_count'] == 1 and head['dispatch_count'] == 0
    assert not (grandchild / 'native-evidence/003/native-intent.json').exists()

    manifest = originals._manifest(grandchild)
    entry = next(row for row in manifest['entries']
        if row['path'] == 'native-evidence/001/breadth-snapshot.json'
        and row['visibility'] == 'host_proof')
    copied = grandchild / originals.FORK_DIRECTORY / entry['storage_path']
    raw, mode = copied.read_bytes(), copied.stat().st_mode & 0o777
    copied.unlink()
    try:
        with pytest.raises((OSError, ValueError, ArchiveError)):
            fork_sources.validate_manifest(grandchild, full=True)
    finally:
        copied.write_bytes(raw)
        copied.chmod(mode)
    altered = raw.replace(b'candidate-1', b'candidate-X')
    assert altered != raw and len(altered) == len(raw)
    copied.unlink()
    copied.write_bytes(altered)
    copied.chmod(mode)
    try:
        with pytest.raises(ValueError, match='content changed'):
            fork_sources.validate_manifest(grandchild, full=True)
    finally:
        copied.unlink()
        copied.write_bytes(raw)
        copied.chmod(mode)
    invalid = copy.deepcopy(selected)
    invalid['history']['prefix']['visibility_root'] = dict(path='host-history/accepted-public/foreign')
    with pytest.raises(ValueError):
        fork_runtime.validate_selected_job(grandchild, c.workspace(grandchild, 3), invalid)

    owner = originals.node(grandchild, 2)
    reference = dict(path='project/nodes/002/artifacts/model.bin', size_bytes=len(b'child-fixed-candidate'))
    external = originals.resolve_ref(owner, reference)
    assert external == child_artifact and external.read_bytes() == b'child-fixed-candidate'
    assert not external.is_relative_to(grandchild)
    external.unlink()
    with pytest.raises((OSError, ValueError)):
        originals.resolve_ref(owner, reference)


@pytest.mark.process_e2e
def test_three_generation_unlaunched_formal_review_keeps_neutral_history(chain, capsys, tmp_path):
    from scidiscovery.research_loop import (
        accepted_budget, controller, delivery_review, experiments, fork_runtime, formal_review)
    from test_fork_execution import remove_parent_controls
    from test_history_handoff import finish

    parent, backend, _, _, config_path, author, aliases = chain
    output = c.workspace(parent, 2) / 'artifacts/package.json'
    assert experiments.main(['--config', str(config_path), 'compile', '--implementation', str(author),
        '--scientific-files', str(aliases), '--output', str(output)]) == 0
    assert capsys.readouterr().out
    assert not backend.prepared and backend.submits == 0
    finish(parent, 2, 'W', [1])
    c.build_job(parent, 3, 'A', [2],
        evidence_return=delivery_review.make('delivery_review', 2, 0))
    assessment, _, record = finish(parent, 3, 'A', [2],
        action='continue_w', selection=['W002-I001'])
    role, parents, instruction, back = formal_review.request_route(
        parent, assessment, c.read(record / 'result.json'), [3])
    selected = c.build_job(parent, 4, role, parents, instruction, back)
    assert c.build_job(parent, 4, role, parents, instruction, back) == selected
    with pytest.raises(ValueError, match='Frozen scientific task changed'):
        c.build_job(parent, 4, role, [3], instruction, back)
    neutral_history = copy.deepcopy(selected['history'])
    assert selected['purpose'] == 'formal_review'
    assert not (parent / 'native-evidence/004/native-intent.json').exists()
    # The synthetic stopped attempts retain their original runner lock slots.
    for step in (1, 2, 3):
        (c.host_record(c.workspace(parent, step)) / 'runner.lock').touch(exist_ok=True)
    with controller._writer(parent):
        pass

    limits = dict(max_tokens=2000, max_seconds=60, max_steps=3)
    for generation, name in enumerate(('review-child', 'review-grandchild'), start=1):
        child = tmp_path / name
        preview = fork_service.preview(parent, 4, child, budget=limits)
        assert preview['status'] == 'fork_preview_ready', preview['blockers']
        fork_service.create(parent, 4, child, budget=limits,
            expected_preview_id=preview['preview_id'],
            operation_id=f'neutral-review-generation-{generation}')
        remove_parent_controls(parent, child)
        fork_runtime.bootstrap(child)
        job = fork_runtime.build_selected_job(child, 4)
        assert job['purpose'] == 'formal_review'
        assert job['history'] == neutral_history
        assert job['history']['prefix']['branch'] != accepted_budget.read(child)['prefix']['branch']
        task = c.read(c.workspace(child, 4) / 'science-task.json')
        assert 'review' in task and 'history' not in task and 'parents' not in task
        assert not (c.workspace(child, 4) / 'inputs/history').exists()
        assert accepted_budget.read(child)['dispatch_count'] == 0
        assert not (child / 'native-evidence/004/native-intent.json').exists()
        with controller._writer(child):
            pass
        parent = child
    assert not backend.prepared and backend.submits == 0
