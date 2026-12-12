"""Helpers for static and browser presentation tests."""
from html.parser import HTMLParser


def element_texts(markup, tag, *, cls=None):
    """Read element text through nested markup, preserving document order."""
    class Elements(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.elements = []

        def handle_starttag(self, name, attrs):
            if name != tag:
                return
            for element in self.elements:
                if element['depth']:
                    element['depth'] += 1
            if cls is None or cls in dict(attrs).get('class', '').split():
                self.elements.append(dict(depth=1, text=[]))

        def handle_endtag(self, name):
            if name == tag:
                for element in self.elements:
                    if element['depth']:
                        element['depth'] -= 1

        def handle_data(self, value):
            for element in self.elements:
                if element['depth']:
                    element['text'].append(value)

    parser = Elements()
    parser.feed(markup.decode() if isinstance(markup, bytes) else markup)
    return [''.join(element['text']) for element in parser.elements]


def browser_result(tmp_path, markup, script, responses, check, setup=''):
    """Observe a local browser after the last simulated HTTP reply."""
    import json
    import os
    import shutil
    import signal
    import subprocess
    import tempfile
    import pytest

    chrome = shutil.which('google-chrome') or shutil.which('chromium')
    if not chrome:
        pytest.skip('Requires existing Chrome or Chromium')
    replies = json.dumps(responses).replace('<', r'\u003c')
    page = tmp_path / 'ui.html'
    page.write_text(f"""<!doctype html><meta charset="utf-8">{markup}<output></output>
<script>
const replies = {replies};
{setup}
window.fetch = async url => {{
  const reply = replies.shift();
  if (!replies.length) setTimeout(() => {{
    document.querySelector('output').textContent = JSON.stringify((() => {{ {check} }})());
  }}, 0);
  return {{ok:true, json:async () => reply}};
}};
</script><script>{script}</script>""", encoding='utf-8')
    # Chrome's Unix socket must fit within the short platform path limit.
    with tempfile.TemporaryDirectory(dir='/tmp') as home:
        command = [chrome, '--headless', '--no-sandbox', '--disable-gpu', '--renderer-process-limit=2',
            '--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND',
            '--user-data-dir=' + home + '/profile', '--dump-dom', '--virtual-time-budget=10000',
            page.as_uri()]
        env = dict(os.environ, HOME=home, TMPDIR=home, XDG_CONFIG_HOME=home)
        with subprocess.Popen(command, env=env, start_new_session=True, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as browser:
            try:
                markup, errors = browser.communicate(timeout=20)
            finally:
                if browser.returncode is None:
                    try: os.killpg(browser.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
            assert browser.returncode == 0, errors
    output, = element_texts(markup, 'output')
    assert output, errors
    return json.loads(output)
