"""Real loopback configuration entry without a research instance or model call."""
from contextlib import contextmanager
import html
import http.client
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import queue
import threading
from urllib.parse import urlencode, urlsplit

import pytest

from scidiscovery.research_loop import contracts as c, instance_ui
from test_execution_authority import prepare
from test_research_config import declaration


@contextmanager
def host(root, key, *, workspace):
    source = Path(instance_ui.__file__).resolve().parents[2]
    command = [sys.executable, '-m', 'scidiscovery.research_loop.cli', 'serve-ui',
        '--workspace' if workspace else '--root', str(root), '--approval-secret-file', str(key), '--port', '0']
    env = dict(os.environ, PYTHONPATH=str(source))
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    connection = None
    try:
        assert select.select([process.stdout], [], [], 8)[0], 'UI did not announce its endpoint'
        endpoint = json.loads(process.stdout.readline())
        assert endpoint['status'] == 'ui_listening'
        url = urlsplit(endpoint['management_url'])
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
        yield connection, url, endpoint
    finally:
        if connection is not None:
            connection.close()
        if process.poll() is None:
            process.terminate()
        process.wait(5)
        process.stdout.close()
        process.stderr.close()


def request(connection, method, path, *, cookie=None, fields=None, origin=None):
    headers = {'Cookie': cookie} if cookie else {}
    body = None
    if fields is not None:
        headers.update({'Content-Type': 'application/x-www-form-urlencoded', 'Origin': origin})
        body = urlencode(fields)
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    return response.status, response.read(), dict(response.getheaders())


def login(connection, url):
    status, _, headers = request(connection, 'GET', url.path + '?' + url.query)
    assert status == 200
    assert headers['Referrer-Policy'] == 'no-referrer'
    return headers['Set-Cookie'].split(';', 1)[0]


def form(page, action, *, prefix=''):
    original = re.search(r'<form\b[^>]*\baction="' + re.escape(prefix) + r'/control/' + re.escape(action) + r'"[^>]*>(.*?)</form>',
        page.decode(), re.S).group(1)
    return {html.unescape(key): html.unescape(value) for key, value in
        re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', original)}


def controls(page, action='configure', *, prefix=''):
    """Collect successful HTML controls as a browser submits the form."""
    from html.parser import HTMLParser

    class Form(HTMLParser):
        def __init__(self):
            super().__init__(); self.active = False; self.values = {}; self.current = None; self.parts = []
            self.options = []; self.option = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'form':
                self.active = attrs.get('action') == prefix + '/control/' + action
            if not self.active:
                return
            if tag == 'input' and attrs.get('name') and attrs.get('type') not in {'submit', 'button'}:
                if attrs.get('type') not in {'checkbox', 'radio'} or 'checked' in attrs:
                    self.values[attrs['name']] = attrs.get('value', 'on' if attrs.get('type') == 'checkbox' else '')
            if tag in {'textarea', 'select'} and attrs.get('name'):
                # Unnamed presentation-only selects are never submitted.
                self.current = (tag, attrs['name']); self.parts = []; self.options = []
            if tag == 'option' and self.current:
                self.option = (attrs.get('value', ''), 'selected' in attrs)

        def handle_data(self, value):
            if self.active and self.current:
                self.parts.append(value)

        def handle_endtag(self, tag):
            if self.active and tag == 'option' and self.current:
                self.options.append(self.option)
            if self.active and self.current and tag == self.current[0]:
                self.values[self.current[1]] = (next((value for value, selected in self.options if selected),
                    self.options[0][0]) if tag == 'select' else ''.join(self.parts))
                self.current = None
            if tag == 'form':
                self.active = False

    parser = Form(); parser.feed(page.decode())
    if action == 'configure': parser.values['mode'] = 'preview'
    return parser.values


def operator_key(tmp_path):
    key = tmp_path / 'operator.key'; key.write_bytes(b'workspace-browser-key-at-least-32bytes'); key.chmod(0o600)
    return key


@pytest.mark.process_e2e
def test_workspace_structured_form_preview_create_and_open_exact_instance(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    config = declaration(workspace)
    original = config.read_bytes()
    (workspace / 'public/objective.md').write_text('Cov task must never silently appear.')
    key = operator_key(tmp_path)
    existing_dir = tmp_path / 'existing'; existing_dir.mkdir()
    existing, _ = prepare(existing_dir, enabled=False)
    frozen = (existing / 'settings.json').read_bytes()
    with host(workspace, key, workspace=True) as (connection, url, endpoint):
        cookie = login(connection, url)
        origin = 'http://' + url.netloc
        _, home, _ = request(connection, 'GET', '/', cookie=cookie)
        assert '研究工作台'.encode() in home and '创建新研究'.encode() in home
        assert b'/control/start' not in home and b'Cov task' not in home
        _, page, headers = request(connection, 'GET', '/new', cookie=cookie)
        assert headers['Referrer-Policy'] == 'same-origin'
        assert b'Cov task' not in page and str(config).encode() not in page
        fields = controls(page)
        assert fields['task_text'] == '' and fields['cfg.budget.max_tokens'] == ''
        assert fields['cfg.budget.max_seconds'] == '' and fields['cfg.budget.max_steps'] == ''
        assert b'config_text' not in page and b'action="/control/create"' not in page
        # A configure token cannot authorize the distinct create action.
        assert request(connection, 'POST', '/control/create', cookie=cookie,
            fields=dict(form(page, 'configure'), selection='unselected'), origin=origin)[0] == 403
        _, page, _ = request(connection, 'GET', '/new', cookie=cookie)
        fields = controls(page)
        fields.update({'task_text': 'Research a new task directly from the form.',
            'cfg.research.root': str(workspace / 'new-instance'), 'cfg.research.public_root': str(workspace / 'public'),
            'advanced_toml': '[agent]\nlauncher = ["never-launched"]\n', 'cfg.agent.model': 'form-model',
            'cfg.budget.max_tokens': '1234', 'cfg.budget.max_seconds': '120', 'cfg.budget.max_steps': '8'})
        assert request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin='null')[0] == 403
        assert request(connection, 'POST', '/control/configure', cookie=cookie,
            fields=dict(fields, csrf='forged'), origin=origin)[0] == 403
        status, invalid, _ = request(connection, 'POST', '/control/configure', cookie=cookie,
            fields=dict(fields, **{'cfg.budget.max_tokens': 'not-a-number'}), origin=origin)
        assert status == 422
        retained = controls(invalid)
        assert retained['task_text'] == fields['task_text'] and retained['cfg.agent.model'] == 'form-model'
        assert retained['cfg.research.root'] == str(workspace / 'new-instance')
        assert retained['cfg.budget.max_tokens'] == 'not-a-number'
        assert retained['advanced_toml'] == fields['advanced_toml']
        assert b'action="/control/create"' not in invalid
        fields = dict(retained, **{'cfg.budget.max_tokens': '1234'})
        status, page, _ = request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin=origin)
        assert status == 200 and b'Research a new task directly from the form.' in page, page.decode(errors='replace')
        assert b'form-model' in page and '确认创建研究'.encode() in page
        assert not (workspace / 'new-instance').exists()
        status, _, headers = request(connection, 'POST', '/control/create', cookie=cookie,
            fields=form(page, 'create'), origin=origin)
        assert status == 303 and headers['Location'].startswith('/instances/1/manage?token=')
        _, _, headers = request(connection, 'GET', headers['Location'])
        child_cookie = headers['Set-Cookie'].split(';', 1)[0]
        status, page, _ = request(connection, 'GET', '/instances/1/', cookie=child_cookie)
        assert status == 200 and b'action="/instances/1/control/start"' in page
        created = workspace / 'new-instance'
        assert c.settings(created)['objective'] == 'Research a new task directly from the form.'
        assert c.settings(created)['model'] == 'form-model' and c.settings(created)['max_tokens'] == 1234
        assert config.read_bytes() == original and not list(created.glob('jobs/*.json'))
        _, page, _ = request(connection, 'GET', '/', cookie=cookie)
        status, _, headers = request(connection, 'POST', '/control/open', cookie=cookie,
            fields=dict(form(page, 'open'), root=str(existing)), origin=origin)
        assert status == 303 and headers['Location'].startswith('/instances/2/manage?token=')
        _, page, _ = request(connection, 'GET', '/new', cookie=cookie)
        assert controls(page)['task_text'] == ''
        reader = login(connection, urlsplit(endpoint['read_url']))
        assert request(connection, 'GET', '/new', cookie=reader)[0] == 403
        assert request(connection, 'POST', '/control/load-config', cookie=reader,
            fields=dict(form(page, 'load-config'), config_path=str(config)), origin=origin)[0] == 403
    assert (existing / 'settings.json').read_bytes() == frozen
    assert not list(existing.glob('jobs/*.json'))


@pytest.mark.process_e2e
def test_optional_external_config_import_edit_save_and_changed_source_reconfirm(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    declaration(workspace)
    folder = tmp_path / 'other-project'; folder.mkdir()
    config = declaration(folder).rename(folder / 'chosen.toml')
    original = config.read_bytes()
    key = operator_key(tmp_path)
    with host(workspace, key, workspace=True) as (connection, url, endpoint):
        cookie = login(connection, url); origin = 'http://' + url.netloc
        _, page, _ = request(connection, 'GET', '/new', cookie=cookie)
        assert request(connection, 'POST', '/control/load-config', cookie=cookie,
            fields=dict(form(page, 'load-config'), config_path=str(key)), origin=origin)[0] == 422
        _, page, _ = request(connection, 'GET', '/new', cookie=cookie)
        status, page, _ = request(connection, 'POST', '/control/load-config', cookie=cookie,
            fields=dict(form(page, 'load-config'), config_path=str(config)), origin=origin)
        assert status == 200
        fields = controls(page); fields['cfg.budget.max_tokens'] = '2345'
        status, page, _ = request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin=origin)
        assert status == 200 and b'Compare alternatives and retain limitations.' in page
        assert config.read_bytes() == original
        config.write_text(config.read_text().replace('max_seconds = 120', 'max_seconds = 121'))
        status, page, _ = request(connection, 'POST', '/control/create', cookie=cookie,
            fields=form(page, 'create'), origin=origin)
        assert status == 200 and '原配置或任务已变化'.encode() in page
        assert not (folder / 'instance').exists() and b'action="/control/create"' not in page
        fields = controls(page); fields['cfg.budget.max_tokens'] = '2345'
        _, page, _ = request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin=origin)
        before_create = config.read_bytes()
        status, _, headers = request(connection, 'POST', '/control/create', cookie=cookie,
            fields=form(page, 'create'), origin=origin)
        assert status == 303 and c.settings(folder / 'instance')['max_tokens'] == 2345
        assert c.settings(folder / 'instance')['max_seconds'] == 121 and config.read_bytes() == before_create
        assert not (workspace / 'instance').exists()
        _, page, _ = request(connection, 'GET', '/new', cookie=cookie)
        fields = controls(page)
        fields.update({'task_text': 'Saved through form', 'cfg.research.root': str(workspace / 'saved-instance'),
            'cfg.research.public_root': str(workspace / 'public'), 'cfg.agent.launcher': 'never-launched',
            'cfg.budget.max_tokens': '100', 'cfg.budget.max_seconds': '10', 'cfg.budget.max_steps': '2',
            'save_path': str(folder / 'saved.toml'), 'mode': 'save'})
        status, exported, headers = request(connection, 'POST', '/control/configure', cookie=cookie,
            fields=dict(fields, mode='export'), origin=origin)
        assert status == 200 and 'attachment' in headers['Content-Disposition']
        assert b'Saved through form' in exported and not (folder / 'saved.toml').exists()
        # A download leaves the browser's original form usable for saving.
        status, page, _ = request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin=origin)
        assert status == 200 and (folder / 'saved.toml').exists()
        assert '配置已保存'.encode() in page and not (workspace / 'saved-instance').exists()
        saved = (folder / 'saved.toml').read_bytes()
        # The following mutating save consumed the original form once; a second
        # save cannot replay it, and the parsed draft remains available.
        status, retry, _ = request(connection, 'POST', '/control/configure', cookie=cookie, fields=fields, origin=origin)
        assert status == 422 and b'Saved through form' in retry
        assert (folder / 'saved.toml').read_bytes() == saved


def test_workspace_home_and_new_do_not_read_implicit_research_config(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    config = declaration(workspace)
    config.write_text('Cov invalid research TOML must not be read')
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    ui.host = '127.0.0.1:18753'
    _, _, headers = ui.get('/manage?token=' + ui.management_token, host=ui.host)
    monkeypatch.setattr(instance_ui.research_config, 'read_declaration',
        lambda *args: pytest.fail('Implicit research config was read'))
    for route in ('/', '/new', '/configuration'):
        status, page, _ = ui.get(route, host=ui.host, cookie=headers['Set-Cookie'])
        assert status == 200 and b'Cov invalid' not in page
    assert not (workspace / 'settings.json').exists()


@contextmanager
def multiple_workspaces(root, key):
    ready = queue.Queue()
    stop = threading.Event()
    failures = []
    def run():
        try:
            instance_ui.serve(root, secret_file=key, workspace=True, multi_workspace=True,
                approval_host=False, on_ready=ready.put, stop_event=stop)
        except Exception as error:
            failures.append(error)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    connection = None
    try:
        endpoint = ready.get(timeout=5)
        url = urlsplit(endpoint['management_url'])
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
        yield connection, url, endpoint
    finally:
        if connection is not None:
            connection.close()
        stop.set(); worker.join(timeout=5)
        assert not worker.is_alive(), 'UI did not stop'
        assert not failures


def test_multiple_workspaces_open_create_and_restart_keep_exact_registered_roots(tmp_path):
    default = tmp_path / 'default'; default.mkdir()
    other = tmp_path / 'chosen-workspace'; other.mkdir()
    public = other / 'public'; public.mkdir()
    (public / 'input.txt').write_text('A fixed public input.')
    deep = tmp_path / 'known' / 'deep' / 'selected'; deep.mkdir(parents=True)
    existing, _ = prepare(deep, enabled=False)
    original = (existing / 'settings.json').read_bytes()
    key = operator_key(tmp_path)
    prefix = '/workspaces/1'
    with multiple_workspaces(default, key) as (connection, url, endpoint):
        cookie = login(connection, url); origin = 'http://' + url.netloc
        _, home, _ = request(connection, 'GET', '/', cookie=cookie)
        reader = login(connection, urlsplit(endpoint['read_url']))
        assert request(connection, 'POST', '/control/workspace-open', cookie=reader,
            fields=dict(form(home, 'workspace-open'), root=str(other)), origin=origin)[0] == 403
        assert request(connection, 'POST', '/control/workspace-open', cookie=cookie,
            fields=dict(form(home, 'workspace-open'), root=str(other)), origin='null')[0] == 403
        status, _, headers = request(connection, 'POST', '/control/workspace-open', cookie=cookie,
            fields=dict(form(home, 'workspace-open'), root=str(other)), origin=origin)
        assert status == 303 and headers['Location'].startswith(prefix + '/manage?token=')
        _, _, headers = request(connection, 'GET', headers['Location'])
        other_cookie = headers['Set-Cookie'].split(';', 1)[0]
        _, page, _ = request(connection, 'GET', prefix + '/', cookie=other_cookie)
        assert b'href="/"' in page and b'action="/workspaces/1/control/open"' in page
        assert request(connection, 'POST', prefix + '/control/open', cookie=cookie,
            fields=dict(form(page, 'open', prefix=prefix), root=str(existing)), origin=origin)[0] == 403
        status, _, headers = request(connection, 'POST', prefix + '/control/open', cookie=other_cookie,
            fields=dict(form(page, 'open', prefix=prefix), root=str(existing)), origin=origin)
        assert status == 303 and headers['Location'].startswith(prefix + '/instances/1/manage?token=')
        _, _, headers = request(connection, 'GET', headers['Location'])
        instance_cookie = headers['Set-Cookie'].split(';', 1)[0]
        status, page, _ = request(connection, 'GET', prefix + '/instances/1/', cookie=instance_cookie)
        assert status == 200 and b'action="/workspaces/1/instances/1/control/start"' in page
        assert b'data-live-url="/workspaces/1/instances/1/live"' in page
        _, page, _ = request(connection, 'GET', prefix + '/new', cookie=other_cookie)
        fields = controls(page, prefix=prefix)
        created = other / 'created'
        fields.update({'task_text': 'Create within the selected workspace.',
            'cfg.research.root': str(created), 'cfg.research.public_root': str(public),
            'cfg.agent.launcher': 'never-launched', 'cfg.agent.model': 'form-model',
            'cfg.budget.max_tokens': '100', 'cfg.budget.max_seconds': '10', 'cfg.budget.max_steps': '2'})
        status, page, _ = request(connection, 'POST', prefix + '/control/configure', cookie=other_cookie,
            fields=fields, origin=origin)
        assert status == 200
        status, _, headers = request(connection, 'POST', prefix + '/control/create', cookie=other_cookie,
            fields=form(page, 'create', prefix=prefix), origin=origin)
        assert status == 303 and headers['Location'].startswith(prefix + '/instances/2/manage?token=')
        assert not (default / 'settings.json').exists()
    with multiple_workspaces(default, key) as (connection, url, _):
        cookie = login(connection, url)
        _, page, _ = request(connection, 'GET', '/', cookie=cookie)
        match = re.search(rb'href="(/workspaces/1/manage\?token=[^"]+)"', page)
        assert match
        _, _, headers = request(connection, 'GET', match.group(1).decode())
        other_cookie = headers['Set-Cookie'].split(';', 1)[0]
        status, page, _ = request(connection, 'GET', prefix + '/', cookie=other_cookie)
        assert status == 200 and str(existing).encode() in page and str(created).encode() in page
        assert b'/workspaces/1/instances/1/manage?' in page and b'/workspaces/1/instances/2/manage?' in page
    assert (existing / 'settings.json').read_bytes() == original
    assert c.settings(created)['objective'] == 'Create within the selected workspace.'


def test_workspace_switcher_counts_loaded_instances_without_discovering_other_workspaces(tmp_path, monkeypatch):
    from scidiscovery.research_loop import workspace_catalog
    monkeypatch.setattr(instance_ui.live.time, 'monotonic', lambda: 100.)
    default = tmp_path / 'default'; default.mkdir()
    chosen = tmp_path / 'chosen'; chosen.mkdir()
    unopened = tmp_path / 'unopened'; unopened.mkdir()
    first_folder = chosen / 'first'; first_folder.mkdir()
    second_folder = chosen / 'second'; second_folder.mkdir()
    first, _ = prepare(first_folder, enabled=False)
    second, _ = prepare(second_folder, enabled=False)
    second_before = (second / 'settings.json').read_bytes()
    for root in (chosen, unopened):
        workspace_catalog.remember(default, 'workspaces', dict(root=str(root)))
    ui = instance_ui.InstanceUI(default, secret_file=operator_key(tmp_path), workspace=True,
                                multi_workspace=True)
    ui.host = '127.0.0.1:18753'
    original = workspace_catalog.discover
    discoveries = []
    def discover(root):
        assert root != unopened, 'Switcher must not discover an unopened workspace for its count'
        discoveries.append(root)
        return original(root)
    monkeypatch.setattr(workspace_catalog, 'discover', discover)
    try:
        _, _, headers = ui.get('/manage?token=' + ui.management_token, host=ui.host)
        cookie = headers['Set-Cookie']
        _, page, _ = ui.get('/', host=ui.host, cookie=cookie)
        # Valid supported-layout instances exist, but this process has not loaded them.
        assert (html.escape(str(chosen)) + '</a> · 已加载 0 个实例').encode() in page
        assert '不代表目录总数'.encode() in page
        assert discoveries == [default]
        child = ui.workspaces[1]
        assert child.instance_roots == [chosen]

        _, _, headers = ui.get('/workspaces/1/manage?token=' + child.management_token, host=ui.host)
        chosen_cookie = headers['Set-Cookie']
        status, page, _ = ui.get('/workspaces/1/', host=ui.host, cookie=chosen_cookie)
        assert status == 200 and str(first).encode() in page and str(second).encode() in page
        first_index = child.instance_roots.index(first)
        second_index = child.instance_roots.index(second)
        second_child = child.children[second_index]
        discoveries.clear()
        _, page, _ = ui.get('/', host=ui.host, cookie=cookie)
        assert (html.escape(str(chosen)) + '</a> · 已加载 2 个实例').encode() in page
        assert (html.escape(str(unopened)) + '</a> · 已加载 0 个实例').encode() in page
        assert discoveries == []

        prefix = '/workspaces/1/instances/' + str(first_index)
        _, _, headers = ui.get(prefix + '/manage?token=' + child.children[first_index].management_token,
                               host=ui.host)
        first_cookie = headers['Set-Cookie']
        _, page, _ = ui.get(prefix + '/delete', host=ui.host, cookie=first_cookie)
        fields = controls(page, 'delete', prefix=prefix)
        fields['confirmation'] = 'DELETE'
        status, _, _ = ui.post(prefix + '/control/delete', host=ui.host, origin='http://' + ui.host,
            cookie=first_cookie, content_type='application/x-www-form-urlencoded',
            body=urlencode(fields).encode())
        assert status == 303 and not first.exists()
        assert child.instance_roots[first_index] == first
        assert child.instance_roots[second_index] == second
        assert child.children[second_index] is second_child
        discoveries.clear()
        _, page, _ = ui.get('/', host=ui.host, cookie=cookie)
        assert (html.escape(str(chosen)) + '</a> · 已加载 1 个实例').encode() in page
        assert discoveries == []
        _, page, _ = ui.get('/workspaces/1/', host=ui.host, cookie=chosen_cookie)
        assert (f'/workspaces/1/instances/{second_index}/manage?token=').encode() in page
        assert (f'/workspaces/1/instances/{first_index}/manage?token=').encode() not in page
        assert (second / 'settings.json').read_bytes() == second_before
    finally:
        ui.translation.close()


def test_registered_identity_and_unsupported_instance_are_isolated_without_directory_scan(tmp_path, monkeypatch):
    from scidiscovery.research_loop import workspace_catalog
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first_dir = tmp_path / 'first'; first_dir.mkdir()
    second_dir = tmp_path / 'second'; second_dir.mkdir()
    first, _ = prepare(first_dir, enabled=False)
    second, _ = prepare(second_dir, enabled=False)
    settings = {first: c.settings(first), second: c.settings(second)}
    for root in (first, second):
        workspace_catalog.remember(workspace, 'instances', dict(root=str(root), goal_id=settings[root]['goal_id']))
    unsupported = dict(settings[first], handoff_protocol=-1)
    monkeypatch.setattr(instance_ui.display, 'settings', lambda root: unsupported if root == first else settings[root])
    # Startup loads only registries and exact originals; it never enumerates a
    # workspace to guess which child directory might be a research instance.
    monkeypatch.setattr(Path, 'iterdir', lambda *args: pytest.fail('UI must not discover directories'))
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    ui.host = '127.0.0.1:18753'
    assert ui.instance_roots == [workspace, first, second]
    with pytest.raises(instance_ui.protocol.UnsupportedProtocol):
        ui._child(1)
    assert ui._child(2).instance == settings[second]['goal_id']
    unsupported = dict(settings[first], goal_id='replacement-identity')
    with pytest.raises(ValueError, match='identity changed'):
        ui._child(1)
    assert workspace_catalog.load(workspace, 'instances')[0]['goal_id'] == settings[first]['goal_id']
    ui.translation.close()


def test_nested_live_mount_composes_prefixes(tmp_path):
    from scidiscovery.research_loop import instance_live
    stream = instance_live.Stream(lambda *args, **kwargs: {}, stop=threading.Event(), gate=threading.BoundedSemaphore(1))
    result = (200, stream, {'Content-Type': 'text/event-stream; charset=utf-8'})
    mounted = instance_ui.InstanceUI._mounted(result, 2)
    instance_ui.InstanceUI._mount(mounted, '/workspaces/1')
    assert stream.mount == '/workspaces/1/instances/2'


def test_open_loads_settings_once_for_registration_and_child_initialization(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    selected = tmp_path / 'selected'; selected.mkdir()
    root, _ = prepare(selected, enabled=False)
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    ui.host = '127.0.0.1:18753'
    _, _, headers = ui.get('/manage?token=' + ui.management_token, host=ui.host)
    cookie = headers['Set-Cookie']
    _, page, _ = ui.get('/', host=ui.host, cookie=cookie)
    original = instance_ui.display.settings
    reads = []
    def settings(selected_root):
        reads.append(selected_root)
        return original(selected_root)
    monkeypatch.setattr(instance_ui.display, 'settings', settings)
    status, _, headers = ui.post('/control/open', host=ui.host, origin='http://' + ui.host,
        cookie=cookie, content_type='application/x-www-form-urlencoded',
        body=urlencode(dict(form(page, 'open'), root=str(root))).encode())
    assert status == 303 and headers['Location'].startswith('/instances/1/manage?token=')
    assert reads == [root]
    # A later request refreshes the mutable source; initialization did not
    # turn the settings into another long-lived authoritative cache.
    ui._child(1)
    assert reads == [root, root]
    ui.translation.close()


def test_workspace_discovers_layouts_deduplicates_and_live_adds_without_reopening_settings(tmp_path, monkeypatch):
    from scidiscovery.research_loop import workspace_catalog
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    folder = workspace / 'first-case'; folder.mkdir()
    first, _ = prepare(folder, enabled=False)
    identity = c.settings(first)['goal_id']
    workspace_catalog.remember(workspace, 'instances', dict(root=str(first), goal_id=identity))
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True,
                                instance_roots=[first])
    ui.host = '127.0.0.1:18753'
    catalog_path = workspace / '.scid-ui/instances.json'
    catalog_before = catalog_path.read_bytes()
    first_before = (first / 'settings.json').read_bytes()
    original = instance_ui.display.settings
    reads = []
    def settings(root):
        reads.append(root)
        return original(root)
    monkeypatch.setattr(instance_ui.display, 'settings', settings)
    monkeypatch.setattr(instance_ui.saved_status, 'status',
                        lambda *args, **kwargs: pytest.fail('List consumer must reuse acquired settings'))
    try:
        initial = ui._loaded_instances(force=True)
        assert str(first) in initial and reads == [first]
        assert ui.instance_roots == [workspace, first]
        assert ui.children[1].instance == identity

        later_folder = workspace / 'later-case/trials/queued/agent/scidiscovery-host'
        later_folder.mkdir(parents=True)
        later, _ = prepare(later_folder, enabled=False)
        later_before = (later / 'settings.json').read_bytes()
        _, _, headers = ui.get('/manage?token=' + ui.management_token, host=ui.host)
        token = ui._browser(headers['Set-Cookie'])
        reads.clear()
        refreshed = ui._live_snapshot(token, '', force=True)['fragments']['live-instances']
        assert str(first) in refreshed and str(later) in refreshed
        assert ui.instance_roots == [workspace, first, later]
        assert sorted(reads) == sorted([first, later])
        assert '/instances/2/manage?token=' in refreshed
        assert workspace_catalog.load(workspace, 'instances') == [dict(root=str(first), goal_id=identity)]
        assert catalog_path.read_bytes() == catalog_before
        assert (first / 'settings.json').read_bytes() == first_before
        assert (later / 'settings.json').read_bytes() == later_before
        assert not list(later.glob('jobs/*.json'))
    finally:
        ui.translation.close()


def test_workspace_discovery_is_transient_and_retains_first_identity_on_replacement(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    first_folder = workspace / 'first'; first_folder.mkdir()
    second_folder = workspace / 'second'; second_folder.mkdir()
    first, _ = prepare(first_folder, enabled=False)
    second, _ = prepare(second_folder, enabled=False)
    first_settings = c.settings(first)
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    failures = []
    original_failure = ui._failure
    def failure(error):
        failures.append(error)
        return original_failure(error)
    monkeypatch.setattr(ui, '_failure', failure)
    try:
        ui._loaded_instances(force=True)
        first_index = ui.instance_roots.index(first)
        first_child = ui.children[first_index]
        assert not (workspace / '.scid-ui/instances.json').exists()
        replacement = dict(first_settings, goal_id='replacement-identity')
        (first / 'settings.json').write_text(json.dumps(replacement))
        healthy_before = (second / 'settings.json').read_bytes()
        refreshed = ui._loaded_instances(force=True)
        assert str(second) in refreshed
        assert any('identity changed' in str(error) for error in failures)
        assert ui.instance_identities[first] == first_settings['goal_id']
        assert ui.children[first_index] is first_child
        with pytest.raises(ValueError, match='identity changed'):
            ui._child(first_index)
        assert (second / 'settings.json').read_bytes() == healthy_before
        assert not (workspace / '.scid-ui/instances.json').exists()
    finally:
        ui.translation.close()


def test_workspace_discovery_isolates_partial_invalid_and_deleted_instances(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    folder = workspace / 'healthy'; folder.mkdir()
    healthy, _ = prepare(folder, enabled=False)
    partial = workspace / 'partial'; partial.mkdir()
    broken = workspace / 'broken'; broken.mkdir()
    (broken / 'settings.json').write_text('{')
    unsupported = workspace / 'unsupported'; unsupported.mkdir()
    (unsupported / 'settings.json').write_text('{}')
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    try:
        page = ui._loaded_instances(force=True)
        assert str(healthy) in page and str(broken) in page and str(unsupported) in page
        assert 'JSONDecodeError' in page and 'UnsupportedProtocol' in page
        assert '<section role="status">' in page and '实例列表可能不完整' in page
        assert '暂不可读' not in page
        cached = ui._loaded_instances()
        assert 'JSONDecodeError' in cached and 'UnsupportedProtocol' in cached
        assert partial not in ui.instance_roots and broken not in ui.instance_roots
        assert unsupported not in ui.instance_roots
        index = ui.instance_roots.index(healthy)
        healthy_settings = (healthy / 'settings.json').read_bytes()
        (healthy / 'settings.json').unlink()
        assert str(healthy) in ui._loaded_instances(force=True)
        assert ui.instance_roots.index(healthy) == index
        failed = ui._workspace_instances_snapshot()
        assert 'error' in failed['rows'][0]
        (healthy / 'settings.json').write_bytes(healthy_settings)
        assert ui._workspace_instances_snapshot() == failed
        assert 'error' not in ui._workspace_instances_snapshot(force=True)['rows'][0]
        (broken / 'settings.json').unlink()
        assert str(broken) not in ui._loaded_instances(force=True)
    finally:
        ui.translation.close()


def test_workspace_list_surfaces_discovery_truncation_on_existing_renderer(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    ui = instance_ui.InstanceUI(workspace, secret_file=operator_key(tmp_path), workspace=True)
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover',
                        lambda root: ([], ['Discovery truncated; instance list is <incomplete>']))
    try:
        page = ui._loaded_instances()
        assert 'truncated' in page and '&lt;incomplete&gt;' in page
        assert '<section role="status">' in page and '暂不可读' not in page
    finally:
        ui.translation.close()


def test_explicit_instance_host_keeps_its_selected_root_without_discovery(tmp_path, monkeypatch):
    root, _ = prepare(tmp_path, enabled=False)
    ui = instance_ui.InstanceUI(root, secret_file=operator_key(tmp_path), approval_host=False)
    monkeypatch.setattr(instance_ui.workspace_catalog, 'discover',
                        lambda *args, **kwargs: pytest.fail('Explicit instance hosts do not discover workspaces'))
    try:
        assert str(root) in ui._loaded_instances(force=True)
        assert ui.instance_roots == [root] and not ui.workspace
    finally:
        ui.translation.close()


@pytest.mark.process_e2e
def test_browser_refresh_retires_absent_transient_without_reusing_mount(tmp_path):
    if os.environ.get('SCID_RUN_BROWSER_CHECK') != '1':
        pytest.skip('Real browser check is opt-in: SCID_RUN_BROWSER_CHECK=1; use the resource supervisor')
    from test_quota_web_recovery import chrome_page

    workspace = tmp_path / 'workspace'; workspace.mkdir()
    folder = workspace / 'transient'; folder.mkdir()
    transient, _ = prepare(folder, enabled=False)
    sibling_folder = tmp_path / 'sibling'; sibling_folder.mkdir()
    sibling, _ = prepare(sibling_folder, enabled=False)
    instance_ui.workspace_catalog.remember(workspace, 'instances',
        dict(root=str(sibling), goal_id=c.settings(sibling)['goal_id']))
    catalog = workspace / '.scid-ui/instances.json'
    original_catalog = catalog.read_bytes()
    original_sibling = (sibling / 'settings.json').read_bytes()
    with host(workspace, operator_key(tmp_path), workspace=True) as (_, url, endpoint):
        with chrome_page(tmp_path) as (call, session_id, evaluate, wait_for):
            call('Page.navigate', dict(url=endpoint['management_url']), session_id)
            wait_for("location.pathname === '/' && document.readyState === 'complete' && "
                "document.body.textContent.includes(" + json.dumps(str(transient)) + ") && "
                "Boolean(document.querySelector('a[href^=\"/instances/1/manage?\"]')) && "
                "Boolean(document.querySelector('a[href^=\"/instances/2/manage?\"]'))")
            sibling_link = evaluate("document.querySelector('a[href^=\"/instances/1/manage?\"]').getAttribute('href')")
            transient.rename(tmp_path / 'externally-moved-instance')
            call('Page.reload', {}, session_id)
            wait_for("location.pathname === '/' && document.readyState === 'complete' && "
                "!document.body.textContent.includes(" + json.dumps(str(transient)) + ") && "
                "!document.querySelector('a[href^=\"/instances/2/manage?\"]') && "
                "Boolean(document.querySelector('a[href^=\"/instances/1/manage?\"]'))")
            assert evaluate("document.querySelector('a[href^=\"/instances/1/manage?\"]').getAttribute('href')") == sibling_link

            later_folder = workspace / 'later'; later_folder.mkdir()
            later, _ = prepare(later_folder, enabled=False)
            call('Page.reload', {}, session_id)
            wait_for("document.readyState === 'complete' && document.body.textContent.includes("
                + json.dumps(str(later)) + ") && "
                "Boolean(document.querySelector('a[href^=\"/instances/3/manage?\"]'))")
            assert not evaluate("Boolean(document.querySelector('a[href^=\"/instances/2/manage?\"]'))")
            evaluate("document.querySelector('a[href^=\"/instances/1/manage?\"]').click(); true")
            wait_for("location.pathname === '/instances/1/' && document.readyState === 'complete' && "
                "Boolean(document.querySelector('form[action=\"/instances/1/control/start\"]'))")
    assert catalog.read_bytes() == original_catalog
    assert (sibling / 'settings.json').read_bytes() == original_sibling


@pytest.mark.process_e2e
def test_existing_root_cli_http_entry_retains_instance_mode(tmp_path):
    root, key = prepare(tmp_path, enabled=False)
    with host(root, key, workspace=False) as (connection, url, endpoint):
        assert endpoint['instance'] == c.settings(root)['goal_id']
        cookie = login(connection, url)
        status, page, _ = request(connection, 'GET', '/', cookie=cookie)
        assert status == 200 and b'action="/control/start"' in page
    assert not list(root.glob('jobs/*.json'))


@pytest.mark.process_e2e
def test_workspace_delete_uses_exact_service_and_reconciles_original_mount_after_lost_response(tmp_path):
    left = tmp_path / 'left'; left.mkdir()
    right = tmp_path / 'right'; right.mkdir()
    root, key = prepare(left, enabled=False)
    sibling, _ = prepare(right, enabled=False)
    sibling_original = (sibling / 'settings.json').read_bytes()
    workspace = tmp_path / 'workbench'; workspace.mkdir()
    with host(workspace, key, workspace=True) as (connection, url, endpoint):
        cookie = login(connection, url)
        origin = f'http://{url.netloc}'
        for selected in (root, sibling):
            _, page, _ = request(connection, 'GET', '/', cookie=cookie)
            values = dict(form(page, 'open'), root=str(selected))
            assert request(connection, 'POST', '/control/open', cookie=cookie, fields=values, origin=origin)[0] == 303
        _, page, _ = request(connection, 'GET', '/', cookie=cookie)
        manage = html.unescape(re.search(r'href="(/instances/1/manage\?token=[^"]+)"', page.decode())[1])
        _, _, headers = request(connection, 'GET', manage)
        child_cookie = headers['Set-Cookie'].split(';', 1)[0]
        _, page, _ = request(connection, 'GET', '/instances/1/delete', cookie=child_cookie)
        # controls() works on unmounted form actions; emulate the browser's
        # namespace here while retaining exactly the issued binding values.
        fields = controls(page.replace(b'action="/instances/1/control/delete"', b'action="/control/delete"'), 'delete')
        assert fields['root'] == str(root) and fields['instance_id'] == c.settings(root)['goal_id']
        original_operation = fields['operation_id']
        fields['confirmation'] = 'DELETE'
        deleted = request(connection, 'POST', '/instances/1/control/delete', cookie=child_cookie, fields=fields, origin=origin)
        assert deleted[0] == 303 and deleted[2]['Location'] == '/instances'
        assert not root.exists() and (sibling / 'settings.json').read_bytes() == sibling_original
        # Treat the response as lost: the original mount still offers exact
        # identity/operation reconciliation without reopening deleted settings.
        _, page, _ = request(connection, 'GET', '/instances/1/delete', cookie=child_cookie)
        retry = controls(page.replace(b'action="/instances/1/control/delete"', b'action="/control/delete"'), 'delete')
        assert retry['operation_id'] == original_operation and retry['root'] == str(root)
        retry['confirmation'] = 'DELETE'
        assert request(connection, 'POST', '/instances/1/control/delete', cookie=child_cookie, fields=retry, origin=origin)[0] == 303
        assert (sibling / 'settings.json').read_bytes() == sibling_original
        _, remaining, _ = request(connection, 'GET', '/', cookie=cookie)
        assert b'/instances/2/manage?token=' in remaining and b'/instances/1/manage?token=' not in remaining


@pytest.mark.process_e2e
def test_backend_refresh_reloads_selected_catalog_without_previewing_task(tmp_path, monkeypatch):
    workspace=tmp_path/'workspace';workspace.mkdir()
    home=tmp_path/'codex-home';home.mkdir()
    (home/'models_cache.json').write_text(json.dumps(dict(models=[dict(slug='codex-listed-model',visibility='list')])))
    monkeypatch.setenv('CODEX_HOME',str(home))
    key=operator_key(tmp_path)
    with host(workspace,key,workspace=True) as (connection,url,endpoint):
        cookie=login(connection,url);origin='http://'+url.netloc
        _,page,_=request(connection,'GET','/new',cookie=cookie)
        fields=controls(page)
        fields.update({'mode':'refresh','task_mode':'file',
            'cfg.research.objective':'missing-task.md','cfg.agent.backend':'protocol',
            'cfg.agent.model':'custom/exact:model[1]','cfg.agent.roles.W.model':'custom/worker:model[2]',
            'advanced_toml':'[agent.native.features]\nfast_mode = false\n'})
        assert request(connection,'POST','/control/configure',cookie=cookie,fields=fields,origin='null')[0]==403
        status,page,_=request(connection,'POST','/control/configure',cookie=cookie,fields=fields,origin=origin)
        assert status==200 and b'data-start-step="2"' in page
        assert b'action="/control/create"' not in page
        assert '未找到'.encode() not in page and b'codex-listed-model' not in page
        fields=controls(page)
        assert fields['cfg.research.objective']=='missing-task.md'
        assert fields['cfg.agent.model']=='custom/exact:model[1]'
        assert fields['cfg.agent.roles.W.model']=='custom/worker:model[2]'
        assert json.loads(fields['native_drafts'])['codex']==dict(features=dict(fast_mode=False))
        fields.update({'mode':'refresh','cfg.agent.backend':'codex'})
        status,page,_=request(connection,'POST','/control/configure',cookie=cookie,fields=fields,origin=origin)
        assert status==200 and b'data-start-step="2"' in page
        assert b'codex-listed-model' in page and b'action="/control/create"' not in page
        restored=controls(page)
        assert restored['cfg.agent.model']=='custom/exact:model[1]'
        assert restored['cfg.agent.roles.W.model']=='custom/worker:model[2]'
        assert restored['cfg.agent.native.features.fast_mode'] == 'false'
        assert 'fast_mode' not in restored['advanced_toml']
        assert b'data-resume-protocol="codex_exec_resume"' in page
        assert not (workspace/'missing-task.md').exists()


@pytest.mark.process_e2e
def test_edit_backend_refresh_keeps_revision_originals_and_unsaved_fields(tmp_path):
    from scidiscovery.research_loop import configuration_updates
    root,key=prepare(tmp_path,enabled=False)
    state=configuration_updates.status(root)
    originals={path:path.read_bytes() for path in (root/'settings.json',tmp_path/'public/objective.md')}
    with host(root,key,workspace=False) as (connection,url,endpoint):
        cookie=login(connection,url);origin='http://'+url.netloc
        _,page,_=request(connection,'GET','/configuration',cookie=cookie)
        fields=controls(page,action='configuration-update')
        revision=fields['expected_revision']
        fields.update({'mode':'refresh','cfg.agent.backend':'protocol',
            'cfg.agent.model':'exact/unsaved:model[1]','authorization_note':'Retain this unsaved adjustment reason.'})
        status,page,_=request(connection,'POST','/control/configuration-update',cookie=cookie,fields=fields,origin=origin)
        assert status==200,page.decode(errors='replace')
        retained=controls(page,action='configuration-update')
        assert retained['expected_revision']==revision
        assert retained['cfg.agent.backend']=='protocol' and retained['rendered_backend']=='protocol'
        assert retained['cfg.agent.model']=='exact/unsaved:model[1]'
        assert retained['authorization_note']=='Retain this unsaved adjustment reason.'
        retained.update({'mode':'refresh','cfg.agent.backend':'codex'})
        status,page,_=request(connection,'POST','/control/configuration-update',cookie=cookie,fields=retained,origin=origin)
        assert status==200,page.decode(errors='replace')
        retained=controls(page,action='configuration-update')
        assert retained['rendered_backend']=='codex'
        assert retained['cfg.agent.model']=='exact/unsaved:model[1]'
        assert retained['authorization_note']=='Retain this unsaved adjustment reason.'
        retained.update({'mode':'refresh','expected_revision':str(int(revision)+1),'cfg.agent.backend':'protocol'})
        status,stale,_=request(connection,'POST','/control/configuration-update',cookie=cookie,fields=retained,origin=origin)
        assert status==422 and '此表单绑定的原身份已变化'.encode() in stale
    assert configuration_updates.status(root)==state
    assert all(path.read_bytes()==content for path,content in originals.items())
    assert not (root/'jobs/001.json').exists()
