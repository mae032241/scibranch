"""Offline mechanical Protocol resume peer; no real provider/session qualification.

Only backend transport seams change. The bootstrap runs the original CLI,
controller and runner modules, including their real admission and publishers.
"""
from pathlib import Path
import runpy
import subprocess
import sys

from scidiscovery.research_loop import backends, contracts as c

POLICY = dict(max_attempts=2, protocol='mechanical-peer-v1', usage_scope='turn')
RUNTIME_BOOTSTRAP = ('import runpy,sys;sys.path.insert(0,sys.argv.pop(1));'
    'runpy.run_module("scidiscovery.research_loop.runtime",run_name="__main__")')


def install(monkeypatch=None):
    put = monkeypatch.setattr if monkeypatch is not None else setattr
    cls = backends.Protocol
    capability, meter = cls.recovery_capability, cls.meter

    def recovery(self, kind):
        return (dict(status='supported', mechanism='offline_mechanical_peer')
            if kind in {'resume', 'automatic_recovery'} else capability(self, kind))

    def policy(self, value):
        if {key: value.get(key) for key in POLICY} != POLICY:
            raise ValueError('Mechanical peer policy changed')

    def session(self, value, workspace, home):
        if (value.get('thread_id') != 'retained-original-thread'
                or str(home) != value.get('home')
                or value.get('path') != str(Path(home)/'session.jsonl')):
            raise ValueError('Mechanical original session identity changed')
        retained = c.read(c.regular(Path(value['path'])))
        if retained != dict(thread_id=value['thread_id'], workspace=str(workspace)):
            raise ValueError('Mechanical original thread/workspace changed')

    def resume(self, args, profile, work, pending, schema, value):
        session(self, value, work, value['home'])
        return [*args, '--mechanical-resume', value['thread_id']], None

    put(cls, 'supports_resume', True)
    put(cls, 'recovery_capability', recovery)
    put(cls, 'validate_resume_policy', policy)
    put(cls, 'validate_resume_session', session)
    put(cls, 'resume', resume)
    put(cls, 'meter', lambda self, home, work, session=None, *, context_state=None:
        meter(self, home, work, None, context_state=context_state))


def install_process():
    install()
    # Pause at the host after the actual peer reports completion. The
    # scientific command must not need write access to the instance root.
    def bind_attempt(self, home, work, session=None):
        event = self.event
        def observe_event(value):
            observed = event(value)
            if observed.get('completed'):
                (work.parents[2]/'pause.request').write_text('Mechanical peer completed')
            return observed
        self.event = observe_event

    backends.Protocol.bind_attempt = bind_attempt
    popen = subprocess.Popen
    peer = str(Path(__file__).resolve())

    def start(args, *positional, **options):
        if (isinstance(args, list) and len(args) > 2 and args[0] == sys.executable
                and args[1] == '-m' and args[2].startswith('scidiscovery.research_loop.')):
            args = [args[0], peer, *args[2:]]
        elif (isinstance(args, list) and len(args) > 2 and args[0] == sys.executable
                and args[1] == '-c' and args[2] == RUNTIME_BOOTSTRAP):
            # Keep the production runtime bootstrap and original source path;
            # only install this explicit mechanical backend before it runs.
            prefix = 'import runpy;runpy.run_path('+repr(peer)+')["install_process"]();'
            args = [*args[:2], prefix+args[2], *args[3:]]
        return popen(args, *positional, **options)

    subprocess.Popen = start


def main():
    install_process()
    module = sys.argv[1]
    sys.argv = [module, *sys.argv[2:]]
    runpy.run_module(module, run_name='__main__')


if __name__ == '__main__':
    main()
