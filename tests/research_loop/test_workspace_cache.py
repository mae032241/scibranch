"""Shared workspace observations over explicit synthetic fixture roots."""
from concurrent.futures import Future
import json
import threading

import pytest

from scidiscovery.research_loop import contracts as c, instance_live as live, instance_ui
from test_execution_authority import prepare
from test_workspace_ui import operator_key


def fixture_instance(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    return prepare(folder, enabled=False)[0]


def start(function):
    """Keep a failed lock-order regression bounded without executor shutdown waits."""
    result = Future()
    def run():
        try:
            result.set_result(function())
        except BaseException as error:
            result.set_exception(error)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def test_get_and_clients_share_workspace_settings_until_ttl_or_force(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first = fixture_instance(tmp_path, 'discovered')
    retained = fixture_instance(tmp_path, 'explicit')
    later = fixture_instance(tmp_path, 'later')
    host = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True,
        instance_roots=[first, retained])
    observed, discoveries, reads, forces = [first], [], [], []
    now = [100.]
    monkeypatch.setattr(live.time, 'monotonic', lambda: now[0])
    def discover(root):
        discoveries.append(root)
        return list(observed), []
    original_settings = instance_ui.display.settings
    def settings(root):
        reads.append(root)
        return original_settings(root)
    original_summary = instance_ui.InstanceUI._summary_snapshot
    def summary(child, **options):
        assert not host.live_cache.lock.locked()
        forces.append(options['force'])
        return original_summary(child, **options)
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover', discover)
    monkeypatch.setattr(instance_ui.display, 'settings', settings)
    monkeypatch.setattr(instance_ui.InstanceUI, '_summary_snapshot', summary)
    tokens = [host.browser.issue(host.instance, maintenance=True) for _ in range(2)]
    try:
        assert str(first) in host._instances_page(tokens[0])[1].decode()
        for token, mount in zip(tokens, ('', '/workspaces/1')):
            value = host._live_snapshot(token, mount)
            assert str(first) in value['fragments']['live-instances']
        assert discoveries == [workspace] and sorted(reads) == sorted([first, retained])
        copied = host._workspace_instances_snapshot()
        copied['rows'][0]['settings']['objective'] = 'changed caller copy'
        assert host._workspace_instances_snapshot()['rows'][0]['settings']['objective'] != 'changed caller copy'
        assert all(token not in json.dumps(host.live_cache.value) for token in tokens)

        observed.append(later)
        assert str(later) not in host._loaded_instances()
        now[0] += live.INTERVAL
        assert str(later) in host._loaded_instances()
        assert len(discoveries) == 2
        assert reads.count(first) == reads.count(retained) == 2 and reads.count(later) == 1
        forces.clear()
        host._live_snapshot(tokens[0], '', force=True)
        assert len(discoveries) == 3 and forces == [True, True, True]
        assert host.instance_roots == [workspace, first, retained, later]
    finally:
        host.translation.close()


@pytest.mark.parametrize('through_child', [False, True])
def test_registration_owner_invalidates_shared_observation(tmp_path, monkeypatch, through_child):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first = fixture_instance(tmp_path, 'first')
    later = fixture_instance(tmp_path, 'later')
    host = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True,
        instance_roots=[first])
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover', lambda root: ([], []))
    try:
        host._loaded_instances()
        child, identity = host.children[1], host.children[1].instance
        owner = child if through_child else host
        owner._register_instance(later, c.settings(later))
        assert host.live_cache.value is None
        assert str(later) in host._loaded_instances()
        assert host.children[1] is child and child.instance == identity
        assert host.instance_roots == [workspace, first, later]
    finally:
        host.translation.close()


def test_deleted_cached_row_does_not_restore_child_or_flash_failure(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first = fixture_instance(tmp_path, 'first')
    sibling = fixture_instance(tmp_path, 'sibling')
    host = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True,
        instance_roots=[first, sibling])
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover', lambda root: ([], []))
    try:
        host._loaded_instances()
        stale = host._workspace_instances_snapshot()
        child, sibling_child = host.children[1], host.children[2]
        materialize = host._materialize_child
        def delete_before_materialize(index, settings, **options):
            if index == 1:
                host._forget_instance(first, child.instance, child=child)
            return materialize(index, settings, **options)
        monkeypatch.setattr(host, '_workspace_instances_snapshot', lambda **options: stale)
        monkeypatch.setattr(host, '_materialize_child', delete_before_materialize)
        page = host._loaded_instances()
        assert str(first) not in page and str(sibling) in page
        assert 1 not in host.children and host.deleted_children[1] is child
        assert host.children[2] is sibling_child and host.instance_roots == [workspace, first, sibling]
        assert host.live_cache.value is None
        with pytest.raises(ValueError, match='explicitly opened'):
            materialize(1, stale['rows'][0]['settings'], expected_root=first)
    finally:
        host.translation.close()


def test_overlapping_workspace_readers_publish_one_observation(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    host = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def discover():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return {}, {}, []
    monkeypatch.setattr(host, '_discover_instances', discover)
    first_thread, first = start(host._workspace_instances_snapshot)
    try:
        assert entered.wait(2)
        def second_read():
            second_started.set()
            return host._workspace_instances_snapshot()
        second_thread, second = start(second_read)
        assert second_started.wait(2)
    finally:
        release.set()
    try:
        assert first.result(timeout=2) == second.result(timeout=2) == dict(rows=[], discovery_errors=[])
        first_thread.join(2); second_thread.join(2)
        assert not first_thread.is_alive() and not second_thread.is_alive()
        assert calls == [1]
    finally:
        host.translation.close()


@pytest.mark.parametrize('mutation', ['register', 'delete'])
def test_mutation_releases_control_before_waiting_for_cache_publication(tmp_path, monkeypatch, mutation):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first = fixture_instance(tmp_path, 'first')
    later = fixture_instance(tmp_path, 'later')
    host = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True,
        instance_roots=[first])
    entered, persisted = threading.Event(), threading.Event()
    original = host._discover_instances
    calls = []
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover', lambda root: ([first], []))
    def discover():
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert persisted.wait(2)
        return original()
    monkeypatch.setattr(host, '_discover_instances', discover)
    monkeypatch.setattr(host, '_remember', lambda *args, **options: persisted.set())
    later_settings = c.settings(later)
    reading_thread, reading = start(host._workspace_instances_snapshot)
    try:
        assert entered.wait(2)
        def mutate():
            if mutation == 'register':
                host._register_instance(later, later_settings)
            else:
                host._forget_instance(first, host.instance_identities[first])
        mutation_thread, changing = start(mutate)
        reading.result(timeout=3)
        changing.result(timeout=3)
        reading_thread.join(2); mutation_thread.join(2)
        assert not reading_thread.is_alive() and not mutation_thread.is_alive()
        assert host.live_cache.value is None
        rows = host._workspace_instances_snapshot()['rows']
        assert [row['root'] for row in rows] == ([str(first), str(later)] if mutation == 'register' else [])
        assert calls == [1, 1]
    finally:
        persisted.set()
        host.translation.close()
