"""Quiescent inventory of native input links left behind after a task."""
from types import SimpleNamespace
import sys

import pytest

from scidiscovery.research_loop import instance_archive as archive, mac_input_view, shared_input_views
from scidiscovery.research_loop.shared_input_views import InputBinding

pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin input registration')


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'instance'
    work = root / 'project/nodes/001'
    projection = work / 'inputs/parents/002/conclusion.json'
    projection.parent.mkdir(parents=True)
    projection.write_bytes(b'{"projected":true}')
    original = root / 'project/global/objective.md'
    original.parent.mkdir()
    original.write_bytes(b'Original question')
    export = tmp_path / 'export'
    export.mkdir()
    (export / 'source.py').write_bytes(b'pass')
    output = work / 'work/retained-experiments/call/outputs/value'
    output.parent.mkdir(parents=True)
    output.write_bytes(b'Recovery material')
    mac_input_view.prepare_links(root, work, [
        InputBinding(projection, projection, 'material'),
        InputBinding(work / 'inputs/global/objective.md', original, 'material'),
        InputBinding(work / 'inputs/code', export, 'code'),
        InputBinding(work / 'work/execution-results/call/outputs/value', output, 'wake'),
    ])
    return root, work, SimpleNamespace(row={'job/001': {'role': 'W'}}.get)


def test_inventory_excludes_only_registered_links_and_keeps_originals(workspace, monkeypatch):
    root, work, head = workspace
    links = [work / name for name in ('inputs/global/objective.md', 'inputs/code',
                                      'work/execution-results/call/outputs/value')]
    before = [link.lstat().st_ino for link in links]
    load = mac_input_view.active_registration
    reads = []

    def observe(root, node):
        reads.append(node)
        return load(root, node)

    monkeypatch.setattr(mac_input_view, 'active_registration', observe)
    rows = {root / row['path']: row for row in archive._inventory(root, head=head)}
    assert reads == [work]
    for link in links:
        assert rows[link]['kind'] == 'excluded'
        assert rows[link]['reason'] == 'verified_derived_input_link'
    assert work / 'inputs/code/source.py' not in rows
    assert [link.lstat().st_ino for link in links] == before
    for path in (work / 'inputs/parents/002/conclusion.json', root / 'project/global/objective.md',
                 work / 'work/retained-experiments/call/outputs/value'):
        assert rows[path]['kind'] == 'file'
    mac_input_view.retire(root, work)
    assert (work / 'inputs/parents/002/conclusion.json').read_bytes() == b'{"projected":true}'


@pytest.mark.parametrize('legacy', [False, True])
def test_inventory_excludes_only_local_call_shm_marker(workspace, legacy):
    from scidiscovery.research_loop import mac_command
    root, work, head = workspace
    records = work / 'work/lineage' if legacy else root / 'host-runtime/experiment-control/001/records'
    call = records / 'calls/check'
    (call / 'outputs').mkdir(parents=True)
    pending = call / mac_command.SHM_PENDING
    output = call / 'outputs' / pending.name
    pending.write_text('scid-' + 'a'*24)
    output.write_text('retained bytes')
    rows = {root / row['path']: row for row in archive._inventory(root, head=head)}
    assert rows[pending]['kind'] == 'excluded' and rows[pending]['reason'] == 'host_private_local_shared_memory'
    assert rows[output]['kind'] == 'file' and pending.exists()


@pytest.mark.parametrize('damage', ['unknown', 'unaccepted', 'relinked', 'regular', 'missing', 'source', 'parent'])
def test_inventory_rejects_unverified_input_links(workspace, damage):
    root, work, head = workspace
    link = work / 'inputs/global/objective.md'
    source = root / 'project/global/objective.md'
    if damage == 'unknown':
        (link.parent / 'other').symlink_to(source)
    elif damage == 'unaccepted':
        head.row = {}.get
    elif damage == 'source':
        source.rename(source.with_name('old'))
        source.write_bytes(b'Original question')
    elif damage == 'parent':
        old = link.parent.rename(root.parent / 'old-parent')
        link.parent.mkdir()
        (old / link.name).rename(link)
    else:
        link.rename(root.parent / 'old-link')
        if damage == 'relinked':
            link.symlink_to(source)
        elif damage == 'regular':
            link.write_bytes(b'Original question')
    with pytest.raises(archive.files.ArchiveError, match='Symbolic link|Registered input link'):
        list(archive._inventory(root, head=head))
    assert (work / 'inputs/code').is_symlink()


@pytest.mark.parametrize('state', ['publishing', 'retiring'])
def test_inventory_requires_completed_input_publication(workspace, state):
    root, work, head = workspace
    store = shared_input_views._binding(root, work).parent / 'mac-inputs'
    if state == 'publishing':
        (store / 'ready').unlink()
    else:
        (store / 'retiring').touch()
    with pytest.raises(archive.files.ArchiveError, match='Invalid workspace input registration'):
        list(archive._inventory(root, head=head))
    assert (work / 'inputs/code').is_symlink()


def test_private_source_uses_volume_alias_key(tmp_path):
    import json
    root = tmp_path.resolve()
    (root / 'jobs').mkdir()
    (root / 'jobs/Sample').touch()
    (root / 'execution-authority').mkdir()
    (root / 'execution-authority/host-key-source.json').write_text(
        json.dumps(dict(source=dict(path=str(root / 'jobs/sample')))))
    record = next(row for row in archive._inventory(root, head=None) if row['path'] == 'jobs/Sample')
    assert record['reason'] == 'declared_private_credential'
