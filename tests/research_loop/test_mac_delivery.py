"""Directory delivery locks down the Darwin leaf before loading the protocol."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scidiscovery.research_loop import generic_delivery as adapter, protocol


def _request(tmp_path):
    target = tmp_path / 'deliver "here"'
    target.mkdir()
    spec = adapter.descriptor(target)
    python = Path(spec['config']['python'])
    stage = tmp_path / 'stage'
    (stage / 'inputs').mkdir(parents=True)
    (stage / 'inputs/artifact').touch()
    original = tmp_path / 'original'
    original.write_bytes(b'exact artifact')
    reference = dict(path=str(original), size_bytes=original.stat().st_size)
    source = Path(protocol.__file__).resolve()
    return spec, dict(phase='promote', operation_id='f' * 64, candidate_id='local',
        context=dict(kind='managed_local_result'), scope=dict(handoff_protocol=protocol.CURRENT),
        stage=str(stage), config=spec['config'], target=spec['target'],
        object_refs=dict(artifact=reference), artifact_ref=reference,
        inputs=[dict(label='runtime-python', invoked_path=str(python), path=str(python.resolve())),
                dict(label='scid-current-protocol', path=str(source), size_bytes=source.stat().st_size)])


def test_confirmation_checks_same_size_replacement_without_republishing(tmp_path):
    _, request = _request(tmp_path)
    selected = tmp_path / 'result'
    original = b'a' * (1024 * 1024) + b'b'
    selected.write_bytes(original)
    request['object_refs']['outputs/result'] = dict(path=str(selected), size_bytes=len(original))
    target = Path(request['target']['directory'])
    paths = {'artifact': tmp_path / 'original', 'outputs/result': selected}
    assert adapter.leaf(request, paths=paths, target=target)['status'] == 'confirmed'
    delivered = target / request['operation_id'] / 'outputs/result'
    replaced = original[:-1] + b'c'
    delivered.write_bytes(replaced)
    confirm = dict(request, phase='confirm')
    result = adapter.leaf(confirm, paths=paths, target=target)
    assert result['status'] == 'unknown' and 'content differs' in result['diagnostic']
    assert delivered.read_bytes() == replaced and selected.read_bytes() == original
    delivered.write_bytes(original)
    assert adapter.leaf(confirm, paths=paths, target=target)['status'] == 'confirmed'


def test_darwin_launcher_replaces_environment_and_working_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    spec, request = _request(tmp_path)
    python = spec['config']['python']
    prefix = [python, '-I', '-B', '-S', spec['adapter']]
    assert spec['launcher_argv'] == [*prefix, '--isolate']
    calls = []
    monkeypatch.setattr(os, 'chdir', calls.append)
    monkeypatch.setattr(os, 'execve', lambda *args: calls.append(args))
    adapter.isolate(request, spec['adapter'])
    assert calls == ['/', (python, [*prefix, '--darwin-leaf'], {'PATH': os.defpath})]


def test_seatbelt_grants_are_parameterized_and_limited_to_selected_paths(tmp_path):
    target = tmp_path / 'target'
    selected = tmp_path / 'objects' / 'file")(allow default)(literal "'
    profile, params = adapter._darwin_profile([selected], target, promote=False)
    names = dict(zip(params[1::2], params[::2]))
    assert set(names) == {os.fsencode(p) for p in {target, selected, *selected.parents}}
    assert b'(allow default)' not in profile and b'file-write' not in profile
    assert b'(allow file-read-metadata)' not in profile
    assert b'(allow file-read* (literal (param "' + names[os.fsencode(selected)] + b'")))' in profile
    promotion, _ = adapter._darwin_profile([selected], target, promote=True)
    assert promotion.splitlines() == [*profile.splitlines(),
        b'(allow file-write* (subpath (param "' + names[os.fsencode(target)] + b'")))']


@pytest.mark.parametrize('phase,status', [('promote', 'failed'), ('confirm', 'unknown')])
def test_seatbelt_refusal_prevents_protocol_execution(tmp_path, monkeypatch, capsys, phase, status):
    _, request = _request(tmp_path)
    request['phase'] = phase

    def refuse(files, target, *, promote):
        assert set(files) == {Path(protocol.__file__).resolve(), tmp_path / 'original'}
        assert target == Path(request['target']['directory']) and promote == (phase == 'promote')
        raise PermissionError('Seatbelt unavailable')

    monkeypatch.setattr(adapter, '_restrict_darwin', refuse)
    monkeypatch.setattr(adapter.runpy, 'run_path', lambda *_: pytest.fail('protocol executed'))
    assert adapter._darwin_leaf(request) == dict(operation_id=request['operation_id'],
        candidate_id=request['candidate_id'], artifact_ref=request['artifact_ref'],
        status=status, note=adapter.PREFLIGHT_FAILED)
    assert 'PermissionError: Seatbelt unavailable' in capsys.readouterr().err
    assert not list(Path(request['target']['directory']).iterdir())


def test_darwin_permission_error_after_publication_leaves_original_for_confirmation(tmp_path, monkeypatch):
    _, request = _request(tmp_path)
    monkeypatch.setattr(adapter, '_restrict_darwin', lambda *args, **kwargs: None)
    rename = os.rename
    publications = []

    def interrupted(source, destination):
        rename(source, destination)
        publications.append(destination)
        raise PermissionError('reply lost after publication')

    monkeypatch.setattr(os, 'rename', interrupted)
    with pytest.raises(PermissionError, match='reply lost after publication'):
        adapter._darwin_leaf(request)
    result = adapter._darwin_leaf(dict(request, phase='confirm'))
    assert result['status'] == 'confirmed' and result['operation_id'] == request['operation_id']
    assert publications == [Path(request['target']['directory']) / request['operation_id']]


def test_probe_fails_if_outside_metadata_is_visible(monkeypatch):
    monkeypatch.setattr(adapter, '_restrict_darwin', lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match='outside metadata'):
        adapter._probe_darwin()


def test_darwin_rejects_linux_namespace_entry(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(sys, 'argv', [adapter.__file__, '--leaf'])
    monkeypatch.setattr(sys, 'stdin', io.StringIO('{}'))
    with pytest.raises(ValueError, match='requires its isolated entry'):
        adapter.runpy.run_path(adapter.__file__, run_name='__main__')


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires real Darwin Seatbelt')
def test_darwin_delivery_probe():
    result = subprocess.run([sys.executable, '-I', '-B', '-S', adapter.__file__, '--probe'],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Requires real Darwin Seatbelt')
def test_darwin_protocol_runs_restricted_for_promotion_and_confirmation(tmp_path):
    spec, request = _request(tmp_path)
    module = tmp_path / 'generic_delivery.py'
    shutil.copyfile(adapter.__file__, module)
    target = Path(request['target']['directory'])
    private = tmp_path / 'private-control'
    private.write_text('private')
    source = tmp_path / 'protocol.py'
    source.write_text(Path(protocol.__file__).read_text() + f'''
import os
assert os.getcwd() == "/" and "PRIVATE_MARKER" not in os.environ
private = Path({str(private)!r})
for check in [private.stat, private.read_bytes, lambda: private.open("r+b")]:
    try:
        check()
    except PermissionError:
        continue
    raise RuntimeError("protocol was allowed access to unrelated data")
manifest = Path({str(target / request['operation_id'] / 'manifest.json')!r})
if manifest.exists():
    try:
        manifest.open("r+b")
    except PermissionError:
        pass
    else:
        raise RuntimeError("confirmation has write access")
''')
    request['inputs'][1].update(path=str(source), size_bytes=source.stat().st_size)
    command = [str(module) if arg == spec['adapter'] else arg for arg in spec['launcher_argv']]
    for phase in ('promote', 'confirm'):
        result = subprocess.run([*command, str(module)], cwd=tmp_path, input=json.dumps(dict(request, phase=phase)),
            env={'PATH': os.defpath, 'PRIVATE_MARKER': 'private'}, text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['status'] == 'confirmed', (result.stdout, result.stderr)
        assert (target / request['operation_id'] / 'artifact').read_bytes() == b'exact artifact'


def test_delivery_rejects_real_ancestor_of_future_root_through_symlink(tmp_path):
    target = tmp_path / 'parent'
    nested = target / 'nested'
    nested.mkdir(parents=True)
    link = tmp_path / 'link'
    link.symlink_to(nested, target_is_directory=True)
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(dict(directory=str(target)), root=link / 'future')
    assert not (nested / 'future').exists()


def test_delivery_skips_non_directory_darwin_alternate(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    root = tmp_path / 'instance'
    target = tmp_path / 'delivery'
    target.mkdir()
    alternate = Path('/System/Volumes/Data') / root.relative_to('/')
    stat = Path.stat

    def alternate_stat(path, *args, **kwargs):
        if path == alternate:
            raise NotADirectoryError
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', alternate_stat)
    assert adapter.directory_target(dict(directory=str(target)), root=root / 'future') == target


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin path aliases')
def test_delivery_protects_control_and_originals_across_aliases(tmp_path, monkeypatch):
    # Exercise the real volume, including case-sensitive APFS on CI.
    target = tmp_path / 'Delivery'
    target.mkdir()
    alias = tmp_path / 'delivery'
    if not alias.exists():
        alias = Path('/System/Volumes/Data') / target.relative_to('/')
    assert alias.samefile(target)
    for ancestor in ('/System/Volumes/Data', '/System/Volumes', '/System'):
        with pytest.raises(ValueError, match='control root'):
            adapter.directory_target(dict(directory=ancestor), root=target)
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(dict(directory='/System/Volumes/Data/usr'), root=Path('/usr/local/example'))
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(dict(directory='/System/Volumes/Data/usr'), root=Path('/usr'))
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(dict(directory='/usr'), root=Path('/system/volumes/data/usr/local/example'))
    spec = dict(directory=str(alias))
    assert adapter.directory_target(spec, root=tmp_path / 'other') == alias
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(spec, root=target / 'future-instance')
    _, request = _request(tmp_path)
    source = target / 'source'
    source.touch()
    request['object_refs']['artifact']['path'] = str(source)
    request['target'] = spec
    monkeypatch.setattr(adapter, '_restrict_darwin', lambda *_a, **_k: pytest.fail('scope granted'))
    with pytest.raises(ValueError, match='selected original'):
        adapter._darwin_leaf(request)


def test_directory_target_excludes_descendants_of_existing_control_root(tmp_path):
    target = tmp_path / 'instance/results'
    target.mkdir(parents=True)
    with pytest.raises(ValueError, match='control root'):
        adapter.directory_target(dict(directory=str(target)), root=target.parent)
    if (tmp_path / 'INSTANCE').exists():
        with pytest.raises(ValueError, match='control root'):
            adapter.directory_target(dict(directory=str(target)), root=tmp_path / 'INSTANCE')


@pytest.mark.parametrize('name', ['manifest.json', 'artifact'])
def test_confirm_rejects_changed_entry_spelling(tmp_path, name):
    spec, request = _request(tmp_path)
    target = Path(spec['target']['directory'])
    paths = dict(artifact=tmp_path / 'original')
    assert adapter.leaf(request, paths=paths, target=target)['status'] == 'confirmed'
    original = target / request['operation_id'] / name
    original.rename(original.with_name('temporary')).rename(original.with_name(name.upper()))
    assert name not in os.listdir(original.parent)
    result = adapter.leaf(dict(request, phase='confirm'), paths=paths, target=target)
    assert result['status'] == 'unknown'


def test_delivery_harness_directory_accepts_declared_files_but_not_overlaps(tmp_path):
    from scidiscovery.research_loop import delivery
    (tmp_path / 'inputs/harness').mkdir(parents=True)
    delivery._reserve_inputs(tmp_path, ['harness/meta.json'])
    with pytest.raises(ValueError, match='overlap'):
        delivery._reserve_inputs(tmp_path, ['harness/meta.json'])


@pytest.mark.parametrize('label', ['.', 'a\x00b', 'harness'])
def test_reserved_delivery_inputs(tmp_path, label):
    from scidiscovery.research_loop import delivery
    with pytest.raises(ValueError, match='label'):
        delivery._reserve_inputs(tmp_path, [label])
    with pytest.raises(ValueError, match='overlap'):
        delivery._reserve_inputs(tmp_path, ['a', 'a/b'])


@pytest.mark.parametrize('names', [('A', 'a'), ('Café/data', 'CAFÉ/other'), ('a', 'a/b')])
def test_delivery_refuses_aliases_before_creating_pending(tmp_path, monkeypatch, names):
    spec, request = _request(tmp_path)
    target = Path(spec['target']['directory'])
    paths = dict(artifact=tmp_path / 'original')
    for item in names:
        key = 'outputs/' + item
        request['object_refs'][key] = request['artifact_ref']
        paths[key] = paths['artifact']
    monkeypatch.setattr(adapter.sys, 'platform', 'darwin')
    with pytest.raises(ValueError, match='overlap|directory'):
        adapter.leaf(request, paths=paths, target=target)
    assert not list(target.iterdir())


def test_alias_of_directory_adapter_cannot_bypass_control_check(tmp_path):
    from scidiscovery.research_loop import delivery
    script = tmp_path / 'alias.py'
    script.symlink_to(adapter.__file__)
    target = tmp_path / 'instance/results'
    target.mkdir(parents=True)
    with pytest.raises(ValueError, match='control root'):
        delivery._local_directory(dict(adapter=str(script), target=dict(directory=str(target))),
                                  root=target.parent)
