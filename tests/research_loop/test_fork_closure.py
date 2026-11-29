"""Owner snapshots preserve opaque bytes without widening scientific task cuts."""
import copy
from pathlib import Path
import shutil

import pytest

from execution_fixtures import execution_registry, remote_registry

from scidiscovery.research_loop import contracts as c, fork_service, fork_sources, originals
from test_fork_source import completed_source
from test_fork_declared_controls import declared_control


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
    reasons = fork_sources._parent_state(root)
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
    with pytest.raises(ValueError, match='content changed|identity changed'):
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
    import time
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
        phase='smoke', deadline_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 10)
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
    manifest = c.read(manifest_path)
    assert manifest['host_proof_digest_version'] == 2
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


def test_pre_patch_fork_manifest_without_host_proof_digest_version_delivers_cleanly(tmp_path, monkeypatch):
    from scidiscovery.research_loop import delivery
    child, root, _, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=True)
    manifest_path = child / originals.MANIFEST
    manifest = c.read(manifest_path)
    assert manifest.pop('host_proof_digest_version') == 2
    stripped = 0
    for entry in manifest['entries']:
        if entry.get('visibility') == 'host_proof' and 'content_sha256' in entry:
            entry.pop('content_sha256')
            stripped += 1
    assert stripped >= 3
    manifest_path.chmod(0o600)
    c.write(manifest_path, manifest)
    fork_sources.validate_manifest(child, full=True)
    for proof in [row['accepted'], row['completed'],
            *[item['proof'] for item in row.get('candidate_registrations', [])]]:
        (root / proof['snapshot']).unlink()
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    item = refs['items'][0]
    assert item['status'] == 'audit_pending'
    assert item['registration'] is not None
    assert item['objects']['artifact']['path'] == str(root / row['outputs'][0]['snapshot'])
    assert delivery.validate_sources(child, refs) == refs
    for bad_version in (1, 3, True, 2.0, '2', None):
        bad_manifest = dict(manifest, host_proof_digest_version=bad_version)
        with pytest.raises(ValueError, match='Fork manifest identity changed'):
            fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_manifest)
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            originals._snapshot(bad_manifest)


def test_v1_fork_manifest_rejects_mixed_host_proof_content_sha256_presence(tmp_path, monkeypatch):
    from scidiscovery.research_loop import delivery
    child, root, _, row, candidate_id, receipts = _managed_delivery_copy(
        tmp_path, monkeypatch, registered=True)
    freeze = getattr(delivery.freeze_sources, '__wrapped__', delivery.freeze_sources)
    refs = freeze(child, receipts, candidate_id=candidate_id)
    assert delivery.validate_sources(child, refs) == refs
    manifest_path = child / originals.MANIFEST
    manifest = c.read(manifest_path)
    assert manifest.pop('host_proof_digest_version') == 2
    # All required entries present in a v1 manifest yields requires_host_proof_digests=True.
    full_v1_snapshot = originals._snapshot(manifest)
    assert full_v1_snapshot.host_proof_digest_version == 1
    assert full_v1_snapshot.requires_host_proof_digests is True
    # Malformed digest on any entry in a v1 manifest fails closed.
    bad_v1 = copy.deepcopy(manifest)
    for entry in bad_v1['entries']:
        if entry['path'] == row['completed']['snapshot']:
            entry['content_sha256'] = 'not-a-hex-digest'
    with pytest.raises(ValueError, match='malformed'):
        originals._snapshot(bad_v1)
    # Mixed presence in a v1 manifest (one required entry stripped, others keep digests) fails closed.
    required = [entry for entry in manifest['entries'] if originals.requires_host_proof_digest(entry)]
    assert len(required) >= 3
    removed = False
    for entry in manifest['entries']:
        if entry['path'] == row['completed']['snapshot']:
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
    # Stripping all required host_proof digests restores pure pre-patch v1 compatibility.
    for entry in manifest['entries']:
        if originals.requires_host_proof_digest(entry):
            entry.pop('content_sha256', None)
    manifest_path.chmod(0o600)
    c.write(manifest_path, manifest)
    pure_v1_snapshot = originals._snapshot(manifest)
    assert pure_v1_snapshot.host_proof_digest_version == 1
    assert pure_v1_snapshot.requires_host_proof_digests is False
    fork_sources.validate_manifest(child, full=False)
    fork_sources.validate_manifest(child, full=True)
    for proof in [row['accepted'], row['completed'],
            *[item['proof'] for item in row.get('candidate_registrations', [])]]:
        (root / proof['snapshot']).unlink()
    rebuilt = freeze(child, receipts, candidate_id=candidate_id)
    assert rebuilt == refs
    assert delivery.validate_sources(child, rebuilt) == rebuilt


def test_originals_manifest_rejects_invalid_host_proof_digest_version_before_caching(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import handoff_state
    root = completed_source(tmp_path)
    child = tmp_path / 'child'
    _copy(root, child)
    manifest_path = child / originals.MANIFEST
    valid = c.read(manifest_path)
    assert valid['host_proof_digest_version'] == 2
    for bad_version in (1, 3, True, 2.0, '2', None):
        manifest_path.chmod(0o600)
        c.write(manifest_path, dict(valid, host_proof_digest_version=bad_version))
        state = SimpleNamespace(fork_manifest=None, fork_prefix={})
        monkeypatch.setattr(handoff_state, 'current', lambda _root, _state=state: _state)
        with pytest.raises(ValueError, match='Unsupported fork source manifest'):
            originals._manifest(child)
        assert state.fork_manifest is None
        assert state.fork_prefix == {}
    manifest_path.chmod(0o600)
    c.write(manifest_path, valid)
    state = SimpleNamespace(fork_manifest=None, fork_prefix={})
    monkeypatch.setattr(handoff_state, 'current', lambda _root, _state=state: _state)
    loaded = originals._manifest(child)
    assert loaded == valid and state.fork_manifest == valid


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
