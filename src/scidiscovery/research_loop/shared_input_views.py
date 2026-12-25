"""Kernel readonly views of exact shared inputs, without changing native policy.

Same-user host processes and pre-existing writable descriptors remain trusted.
Only the assigned workspace and explicit framework mappings are inventoried.
"""
import json
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

DYNAMIC_ROOTS = ('retained-experiments', 'execution-results', 'retained-implementations')
EXPERIMENT_BIN = Path('work/.task-bin')
# Launch capability bounds, independent of optional storage quotas. No bytes are read.
ALIAS_MAX_ENTRIES = 100_000
ALIAS_SECONDS = 15
MAX_HISTORY_CODE_COMMITS = 512
HISTORY_CODE_CALL_ID = 'history:code.git'
_CAPABILITIES = set()
_CAPABILITY_SCOPE = None
_UNLOADED_AUTHOR = object()


class _BwrapCommand(list):
    """Owned bwrap argv with its constructor's exact control/command boundary."""

    def __init__(self, arguments, *, command_index):
        super().__init__(arguments)
        if type(command_index) is not int or not 1 <= command_index <= len(self):
            raise ValueError('An owned bwrap command requires an exact command boundary')
        self.command_index = command_index


@contextmanager
def popen_arguments(command):
    """Keep owned bwrap control arguments outside execve's argv size limit.

    The descriptor lives only across Popen. bwrap consumes and closes its
    --args descriptor before executing the scientific child. Other launchers
    retain their original argv and receive no inherited descriptors.
    """
    if not isinstance(command, _BwrapCommand):
        yield command, ()
        return
    if not command:
        raise ValueError('An owned bwrap command requires its executable')
    if b'\0' in os.fsencode(command[0]):
        raise ValueError('bwrap arguments must not contain NUL bytes')
    with tempfile.TemporaryFile() as arguments:
        for index in range(1, len(command)):
            encoded = os.fsencode(command[index])
            if b'\0' in encoded:
                raise ValueError('bwrap arguments must not contain NUL bytes')
            if index < command.command_index:
                arguments.write(encoded)
                arguments.write(b'\0')
        arguments.seek(0)
        descriptor = arguments.fileno()
        yield [command[0], '--args', str(descriptor), *command[command.command_index:]], (descriptor,)


def _unsupported(message):
    from .experiments import UnsupportedExecution
    return UnsupportedExecution('Shared input readonly view unsupported: ' + message)


def _record_alias_mismatch(sources, path, *, mismatch, was_protected, now_protected):
    """Private bounded diagnosis from this producer's observations; no new reads.

    The public refusal stays unchanged. A mutable publisher and a protected
    original can trip the same guard; neither is safe to exempt by basename.
    """
    record = sources['native']['record']
    if record is None:return
    work = sources['work']
    if path == work / 'work/experiment/response.json':entry = 'bridge_response'
    elif path == work / 'work/experiment/submit.json':entry = 'bridge_submission'
    elif path == work / 'work/budget-status.json':entry = 'budget_advice'
    else:entry = 'protected_entry' if was_protected else 'other_workspace_entry'
    # All values are fixed labels or booleans, never paths, native IDs, source
    # hashes, authentication, exception text or scientific/tool input bytes.
    if mismatch not in {'inode_changed', 'file_type_changed', 'link_count_changed'}:
        return
    from . import contracts as c
    try:
        c.write(Path(record) / 'shared-input-launch-diagnostic.json', dict(
            version=1, scope='private_engineering_diagnostic_not_scientific_evidence',
            stage='workspace_recheck', entry_kind=entry, mismatch=mismatch,
            was_protected=bool(was_protected), now_protected=bool(now_protected)))
    except (OSError, ValueError):
        pass  # Diagnostic publication can never admit or replace the refusal.


def _exact(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path or any(p.is_symlink() for p in (path, *path.parents)):
        raise _unsupported('an exact ordinary path changed')
    return path


def experiment_python_environment():
    """Bind current imports and preserve the explicitly supplied startup bundle."""
    paths = [str(Path(__file__).resolve().parents[2])]
    for entry in os.environ.get('PYTHONPATH', '').split(os.pathsep):
        if entry:
            path = str(Path(entry).resolve())
            if path not in paths:paths.append(path)
    return dict(PYTHONPATH=os.pathsep.join(paths))


def isolated_host_python(entry):
    """Keep the active thin installation without admitting cwd or PYTHONPATH."""
    root = str(Path(__file__).resolve().parents[2])
    bootstrap = (f'import sys; sys.path.insert(0, {root!r}); import scidiscovery; '
                 f'\nif scidiscovery.__file__ != {str(Path(root)/"scidiscovery/__init__.py")!r}: '
                 'raise ImportError("Original SciBranch package unavailable")\n')
    return [sys.executable, '-I', '-c', bootstrap + entry]


def experiment_import_roots():
    """Use the same package roots for the isolated macOS client and its read grants."""
    import sysconfig
    return tuple(dict.fromkeys((Path(__file__).resolve().parents[2],
        *(Path(sysconfig.get_path(key)).resolve() for key in ('purelib', 'platlib')))))


def experiment_python_command(module):
    """Use this installation ahead of caller cwd, including on Python 3.10."""
    if sys.platform == 'darwin' and module == 'scidiscovery.research_loop.worker_execution_bridge':
        # Resolve the whole uv link chain before exec. The canonical interpreter
        # has no venv context, so bind its client imports explicitly.
        roots = [str(path) for path in experiment_import_roots()]
        bootstrap = (f'import sys,runpy;sys.path[:0]={roots!r};'
                     f'runpy.run_module({module!r},run_name="__main__",alter_sys=True)')
        return [str(Path(sys.executable).resolve(strict=True)), '-I', '-S', '-B', '-c', bootstrap]
    source = str(Path(__file__).resolve().parents[2])
    bootstrap = ('import sys;'
        f'sys.path[:]=[{source!r}]+[p for p in sys.path if p and p!={source!r}];'
        f'import runpy;runpy.run_module({module!r},run_name="__main__",alter_sys=True)')
    return [sys.executable, '-c', bootstrap]


def prepare_experiment_launcher(work, command):
    """Publish the current task's thin executable; existing bridge owns admission."""
    import shlex
    from .worker_execution_bridge import SUBMISSION_DIRECTORY
    work=_exact(work)
    expected=[sys.executable,'-m','scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory',str(work/SUBMISSION_DIRECTORY)]
    same_turn = [*expected, '--same-turn-wait']
    fixed = command
    if command[-1:] == ['--']:
        fixed = command[:-1]
        if fixed and fixed[-1].startswith('--rpc-timeout-seconds='):
            value = fixed[-1].partition('=')[2]
            if not (value.isascii() and value.isdecimal() and 0 < int(value) <= 2**31-1):
                raise ValueError('Invalid task-bound bridge transport timeout')
            fixed = fixed[:-1]
    if (fixed not in (expected, same_turn)
            and not (command[-1:] == ['--'] and fixed == [*same_turn, '--allow-early-receipt'])):
        raise ValueError('Experiment launcher requires its exact task-bound bridge command')
    directory=_exact(work/EXPERIMENT_BIN)
    directory.mkdir(mode=0o700,exist_ok=True)
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise _unsupported('experiment launcher directory is not ordinary')
    copy_command = [str(Path(sys.executable).resolve(strict=True)), '-I', '-S', '-B',
                    str(Path(__file__).resolve().with_name('work_copy.py')), str(work)]
    _publish_task_tool(directory/'work-copy', '#!/bin/sh\nexec '+shlex.join(copy_command)+' "$@"\n')
    environment=experiment_python_environment()
    launch=[*experiment_python_command(expected[2]),*command[3:]]
    if launch[-1] != '--':
        launch.append('--')
    content=('#!/bin/sh\nexport PYTHONPATH='+shlex.quote(environment['PYTHONPATH'])+
        '\nexec '+shlex.join(launch)+' "$@"\n')
    return _publish_task_tool(directory/'exp', content)


def _publish_task_tool(target, content):
    target = _exact(target)
    if target.exists() and not stat.S_ISREG(target.lstat().st_mode):
        raise _unsupported('task launcher is not ordinary')
    descriptor,temporary=tempfile.mkstemp(prefix=f'.{target.name}-',dir=target.parent)
    try:
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(content.encode('utf-8'));stream.flush();os.fsync(stream.fileno())
            os.fchmod(stream.fileno(),0o555)
        os.replace(temporary,target)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)
    return target


def _identity(path):
    try:
        info = _exact(path).stat()
    except FileNotFoundError as error:
        raise _unsupported('a bound input directory is missing or replaced') from error
    if not stat.S_ISDIR(info.st_mode):
        raise _unsupported('a fixed input directory changed')
    return [info.st_dev, info.st_ino]


def _binding(root, work):
    root, work = Path(root).absolute(), Path(work).absolute()
    if not work.is_relative_to(root):
        raise _unsupported('workspace is outside its exact instance')
    return root / 'host-runtime/shared-input-views' / work.relative_to(root) / 'binding.json'


def _load_dynamic_binding(root, work):
    """Own one declaration read at a preparation or publication boundary."""
    from . import atomic_files
    root, work = _exact(root), _exact(work)
    path = _binding(root, work)
    paths = [work, work / 'work', *[work / 'work' / item for item in DYNAMIC_ROOTS]]
    if not path.exists():
        for directory in paths:
            _exact(directory).mkdir(exist_ok=True)
        value = dict(workspace=str(work), directories=[dict(path=str(p), identity=_identity(p)) for p in paths])
        atomic_files.publish_bytes(path, (json.dumps(value, sort_keys=True) + '\n').encode(), existing_ok=True)
    from . import contracts as c
    value = c.read(c.regular(_exact(path)))
    _observe_dynamic_binding(root, work, value)
    return value


def _observe_dynamic_binding(root, work, value):
    """Observe current directory identities against the already read declaration."""
    paths = [work, work / 'work', *[work / 'work' / item for item in DYNAMIC_ROOTS]]
    expected = dict(workspace=str(work), directories=[dict(path=str(p), identity=_identity(p)) for p in paths])
    if (value.get('workspace')!=expected['workspace'] or value.get('directories')!=expected['directories']
            or set(value)-{'workspace','directories','holders'}):
        raise _unsupported('a bound workspace or retained root was replaced; publication refused')
    for holder,identity in value.get('holders',{}).items():
        if _identity(Path(holder))!=identity:
            raise _unsupported('a bound private original holder was replaced; publication refused')


def dynamic_root(root, work, name):
    """Create the fixed roots once; later publication must use the same inodes."""
    if name not in DYNAMIC_ROOTS:
        raise ValueError('Unknown shared input publication root')
    work = Path(work)
    _load_dynamic_binding(root, work)
    return work / 'work' / name


def workspace_arguments(root, work, *, target_work=None, readonly=False):
    """Install parent mountpoints before a launcher's context/remapping overlays."""
    work = _exact(work)
    target = Path(target_work) if target_work is not None else work
    dynamic_root(root, work, DYNAMIC_ROOTS[0])
    mode = '--ro-bind' if readonly else '--bind'
    return [mode, str(work), str(target), mode, str(work / 'work'), str(target / 'work')]


def task_project(job):
    """A neutral review retains the frozen project policy without a project view."""
    return None if job.get('formal_review') else job.get('project')


def project_targets(project, *, writable):
    """Exact namespace grants; the base itself is never a writable root."""
    if project is None:return []
    base = Path(project['base_root'])
    names = [*(project['editable'] if writable else []), *project['scratch'], *project['outputs']]
    return [base / name for name in names]


def project_overlap(project, mappings):
    """Reject exact scientific-input aliases intersecting a project write view."""
    if project is None:return
    targets = project_targets(project, writable=True)
    for source, destination in mappings:
        for path in (Path(source), Path(destination)):
            if any(path.is_relative_to(target) or target.is_relative_to(path) for target in targets):
                raise _unsupported('a declared project directory overlaps an exact scientific input')


def load_project_base_facts(project, *, writable, code_tree=None, context=None):
    """One bounded tracked-index observation, never a physical base-tree walk."""
    from . import project_layout
    code_view=writable or code_tree is not None
    excluded=[*(project['editable'] if code_view else []),*project['scratch'],*project['outputs']]
    identities=[]
    with project_layout._base_view(project,context=context,exclude=excluded) as (base,tree,deadline):
        for name in tree:
            deadline.remaining_seconds();path=_exact(base/name)
            try:info=path.lstat()
            except FileNotFoundError:
                if any(name.startswith(item+'/') for item in excluded):continue
                raise _unsupported('a tracked readonly project original is missing') from None
            if not stat.S_ISREG(info.st_mode):
                raise _unsupported('tracked project originals must be ordinary files')
            identities.append((info.st_dev,info.st_ino))
    return dict(project=project,excluded=excluded,identities=tuple(identities))


def load_execution_original_facts(root,job,work,*,native,base_facts=None):
    """Named controls and Git originals share Pi's bounded alias inventory.

    Selecting no Skill mounts must not discard the selected Skill source inodes.
    Their exact binding was already validated by the native operation owner.
    """
    from . import contracts as c
    paths=[];holders=[]
    named=[root/'settings.json',root/'jobs'/f'{job["step"]:03d}.json']
    named.extend(native['record']/name for name in
        ('native-intent.json','native-execution-permissions.json','experiment-config.json'))
    for path in named:
        if path.exists() or path.is_symlink():paths.append(c.regular(_exact(path)))
    holder,_=_private_git_arguments(root)
    paths.append(holder);holders.append(holder)
    project=task_project(job)
    if project is not None:
        if base_facts['project']!=project:raise _unsupported('project originals belong to another base')
        base=_exact(project['base_root']);repository=_exact(base/'.git')
        paths.append(repository);holders.extend((base,repository))
    binding=job.get('skill_binding')
    if binding is not None:
        paths.extend(_exact(Path(binding['root'])/item) for item in binding['items'])
    return dict(protected_sources=tuple(paths),protected_holders=tuple(holders),
        protected_identities=() if base_facts is None else base_facts['identities'])


def _project_readonly_aliases(project, work, target, mappings, *, context=None,
                              output_artifacts=None, readonly_paths=()):
    """Project writable bind aliases must receive every final readonly overlay."""
    if project is None:return []
    if output_artifacts is not None:
        return [(path,Path(project['base_root'])/name/path.relative_to(Path(output_artifacts)/'project'/name))
            for name in project['outputs'] for path in readonly_paths
            if path.is_relative_to(Path(output_artifacts)/'project'/name)]
    from . import project_layout
    layout = project_layout.code_roots(project, work)
    backings = [(target / entry['source'].relative_to(work), entry['target'])
        for entry in layout['editable']]
    backings.extend((target / 'artifacts/project' / name, Path(project['base_root']) / name)
        for name in project['outputs'])
    aliases = {}
    for destination, source in mappings.items():
        if context is not None:context.remaining_seconds()
        destination, source = Path(destination), Path(source)
        for backing, visible in backings:
            if destination.is_relative_to(backing):
                aliases[str(visible / destination.relative_to(backing))] = source
            elif backing.is_relative_to(destination):
                # A readonly parent overlay also replaces the corresponding
                # writable subtree; do not leave its pre-overlay base alias.
                original = _exact(source / backing.relative_to(destination))
                if not original.exists():
                    raise _unsupported('a readonly parent view omits a declared project backing directory')
                aliases[str(visible)] = original
    return [(source, Path(destination)) for destination, source in aliases.items()]


def _project_directory(path):
    path = Path(path)
    for parent in reversed((path, *path.parents)):
        _exact(parent)
        if not parent.exists():parent.mkdir(mode=0o700)
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise _unsupported('a project backing directory is not ordinary')
    return path


def project_arguments(project, work, *, code_tree=None, artifacts, writable, context=None, base_facts=None):
    """Whole readonly base, hidden root .git, and declared directory overlays.

    A run consumes an exact materialized commit, including absent empty roots;
    it never reads the current editable directories in the physical base. Host
    preparation may create missing empty directories for declared mountpoints;
    readonly host bases must already contain those directories.
    """
    if project is None:return []
    from . import project_layout
    base = _exact(project['base_root'])
    work, artifacts = _exact(work), _exact(artifacts)
    if writable and code_tree is not None:
        raise _unsupported('a writable project cannot use a retained code export')
    layout = project_layout.code_roots(project, work)
    code_view = writable or code_tree is not None
    excluded = [*(project['editable'] if code_view else []), *project['scratch'], *project['outputs']]
    if base_facts is None:project_layout.verify_base(project, context=context, exclude=excluded)
    elif base_facts['project']!=project or base_facts['excluded']!=excluded:
        raise _unsupported('project base facts belong to another directory view')
    targets = [base / name for name in excluded]
    for protected in (work, artifacts, *([Path(code_tree)] if code_tree is not None else [])):
        if protected.is_relative_to(base) or base.is_relative_to(protected):
            raise _unsupported('project base overlaps its private backing directories')
    for target in targets:
        if context is not None:context.remaining_seconds()
        try:
            _project_directory(target)
        except OSError as error:
            raise _unsupported('readonly host project bases require precreated declared mountpoint directories') from error
    repository = _exact(base / '.git')
    if not repository.is_dir():
        raise _unsupported('project Git control requires an ordinary directory')
    arguments = ['--ro-bind', str(base), str(base),
        '--tmpfs', str(repository), '--remount-ro', str(repository)]
    for entry in layout['editable'] if code_view else []:
        source = Path(code_tree) / entry['relative'] if code_tree is not None else entry['source']
        destination = entry['target']
        if code_tree is not None and not source.exists():
            arguments.extend(['--tmpfs', str(destination), '--remount-ro', str(destination)])
        else:
            source = _exact(source)
            if not source.is_dir():raise _unsupported('an exact project code directory is missing')
            arguments.extend(['--bind' if writable else '--ro-bind', str(source), str(destination)])
    for name in project['scratch']:
        arguments.extend(['--tmpfs', str(base / name)])
        if not writable and code_tree is None:arguments.extend(['--remount-ro', str(base / name)])
    for name in project['outputs']:
        source = _project_directory(artifacts / 'project' / name)
        arguments.extend(['--bind' if writable or code_tree is not None else '--ro-bind', str(source), str(base / name)])
    if context is not None:context.remaining_seconds()
    return arguments


class _Inventory:
    def __init__(self, context=None):
        from .storage_policy import Deadline
        self.context = Deadline(ALIAS_SECONDS, upstream=context)
        self.count = 0
        self.protect_metadata = False
        self.metadata = []
        self.link_facts = {}
        self.observe_links = False
        self.reject_links = False
        self.directory_facts = {}

    def check(self):
        self.context.remaining_seconds()
        self.count += 1
        if self.count > ALIAS_MAX_ENTRIES:
            raise _unsupported('workspace alias inventory exceeds the launch metadata capability limit')

    def walk(self, path):
        self.check()
        info = path.lstat()
        if self.protect_metadata and path.name in {'.git', '.agents', '.codex', '.aws', '.pi'}:
            if stat.S_ISLNK(info.st_mode):
                raise _unsupported('workspace metadata must not redirect through a symlink')
            self.metadata.append(path)
        if stat.S_ISREG(info.st_mode):
            if self.observe_links:self.link_facts[path] = info.st_nlink
            yield path, (info.st_dev, info.st_ino)
        elif stat.S_ISDIR(info.st_mode):
            if self.protect_metadata:self.directory_facts[path] = (info.st_dev, info.st_ino)
            # Streaming metadata only: no recursive host/cache/extra-root scan.
            with os.scandir(path) as entries:
                for entry in entries:
                    yield from self.walk(Path(entry.path))
        elif stat.S_ISLNK(info.st_mode):
            if self.reject_links:
                raise _unsupported('selected Skill resources must not redirect through symlinks')
        else:
            raise _unsupported('workspace alias inventory contains an unsupported file type')


def _pin_holders(root, work, holders):
    """Extend the one ephemeral launch binding; existing roots never rebind."""
    from . import atomic_files
    value=_load_dynamic_binding(root,work)
    path=_binding(root,work)
    identities=dict(value.get('holders',{}))
    for holder in holders:identities[str(holder)]=_identity(holder)
    if identities!=value.get('holders',{}):
        value['holders']=identities
        atomic_files.replace_bytes(path,(json.dumps(value,sort_keys=True)+'\n').encode(),mode=0o400)
    return value


def _host_aliases(root, work, inventory, job, record, binding):
    """Protect the current job's framework aliases and publication holders.

    Historical nodes retain their sealed bindings. Only sources actually selected
    for this launch enter the mount plan; old jobs and attempts are not reopened.
    """
    from . import contracts as c
    aliases=[];holders=[]
    def existing(path):
        inventory.check()
        if path.exists() or path.is_symlink():
            aliases.append(_exact(path))
    if 'step' not in job:return aliases,binding
    step=job['step']
    node=c.workspace(root,step)
    for relative in ('inputs','conclusion.json',*[f'work/{name}' for name in DYNAMIC_ROOTS]):
        existing(node/relative)
    origin=c.host_record(node)
    for current in dict.fromkeys((origin,record or origin)):
        for name in ('science-result.schema.json','science-output.json','author-science-context'):
            existing(current/name)
    # The whole per-step context belongs to control, including later attempts.
    existing(root/'host-recovery/author-context'/f'{step:03d}')
    if job.get('role')=='W':
        record_directory=root/'host-runtime/experiment-control'/f'{step:03d}'/'records'
        private=root/'host-runtime/experiment-control'/f'{step:03d}'
        for holder in (record_directory,private/'scientific-output-views',
                private/'implementations',origin/'compiled-implementations'):
            inventory.check();_exact(holder).mkdir(parents=True,exist_ok=True,mode=0o700)
            _identity(holder);aliases.append(holder);holders.append(holder)
        # Legacy outputs belong only to this current job's compiler inventory.
        with os.scandir(origin/'compiled-implementations') as implementations:
            for implementation in implementations:
                inventory.check();directory=_exact(Path(implementation.path))
                compiler=directory/'compiler.json'
                if not compiler.exists():continue
                value=c.read(c.regular(compiler,limit=32*1024*1024))
                output=Path(value['output']['path'])
                if not output.is_relative_to(root):
                    raise _unsupported('a retained compiler alias escaped its instance')
                existing(output)
    binding=_pin_holders(root,work,holders)
    return aliases,binding


def _load_native_facts(root, job, *, native=None, input_policy=None):
    """Load an unknown accepted chain once, or consume the caller's exact chain.

    A prepared node without an initial intent or continuation candidate has no
    wake or author context and needs no historical accepted-chain traversal.
    """
    from . import accepted_budget, contracts as c, execution
    if 'step' not in job:return dict(record=None, intent={}, records=(), input_policy=input_policy)
    origin = execution.origin(root, job['step'])
    if native is not None:
        record, intent = Path(native['record']), native['intent']
        attempt = intent.get('attempt', 0)
        expected = origin if attempt == 0 else origin / 'continuations' / f'{attempt:03d}'
        if (record != expected or intent.get('task_ref') != dict(path=str(Path(root)/'jobs'/f'{job["step"]:03d}.json'))
                or intent.get('step', job['step']) != job['step']):
            raise _unsupported('native facts belong to another task or attempt')
        records = tuple(origin if number == 0 else origin/'continuations'/f'{number:03d}'
            for number in range(attempt + 1))
        return dict(native, record=record, intent=intent, records=records, input_policy=input_policy)
    initial = (origin/'native-intent.json').exists()
    candidates = False
    if not initial:
        directory = origin/'continuations'
        if directory.exists():
            if directory.resolve() != directory:
                raise ValueError('Native continuation directory changed')
            candidates = any(directory.iterdir())
    if not initial and not candidates:
        if input_policy is not None and accepted_budget.native_attempt(root, job['step'], origin,
                head=input_policy['head']) is not None:
            raise _unsupported('an accepted native intent is missing')
        return dict(record=origin, intent={}, records=(origin,), input_policy=input_policy)
    if input_policy is None:
        base = c.settings(root)
        head = accepted_budget.load(root, base=base)
        policy = c.settings_for_job(root, job, base=base, head=head)
        input_policy = dict(base=base, policy=policy, head=head)
    rows = tuple(execution.accepted_intents_from_facts(root, job['step'], job=job,
        task_ref=c.record_ref(Path(root)/'jobs'/f'{job["step"]:03d}.json'), **input_policy))
    if not rows:
        if initial:raise _unsupported('an existing native intent has no accepted owner')
        return dict(record=origin, intent={}, records=(origin,), input_policy=input_policy)
    records = tuple(path for path, _ in rows)
    seal = origin/'result-identity.json'
    if seal.exists() and c.read(c.regular(seal)).get('execution_ref') != execution._reference(records):
        raise ValueError('Sealed native execution reference changed')
    return dict(record=records[-1], intent=rows[-1][1], records=records, input_policy=input_policy,
                prior_intents=dict(rows[:-1]))


def _load_wake_facts(root, job, native):
    from . import contracts as c, execution, experiments as e, originals
    mappings, documents, resolved = [], {}, []
    for record, intent in native.get('prior_intents', {}).items():
        documents[record / 'native-intent.json'] = intent
    def resolve(reference):
        for declaration, path in resolved:
            if declaration == reference:return path
        path = originals.resolve_root_ref(root, reference)
        resolved.append((reference, path))
        return path
    def document(path):
        if path not in documents:documents[path] = c.read(path)
        return documents[path]
    # The same W may consume several batches before yielding its result. Keep
    # every selected wake's original outputs available in later turns, including
    # reentry and temporary native recovery, using the existing exact chain.
    references=[]
    for record in native['records']:
        intent=(native['intent'] if record==native['record'] else
            document(c.regular(record/'native-intent.json')))
        for reference in (intent.get('execution_wake') or {}).get('observations', []):
            if reference not in references:references.append(reference)
    for reference in references:
        observed = document(resolve(reference))
        accepted = document(resolve(observed['accepted']))
        attempt = accepted.get('native_attempt', {}).get('number', 0)
        record = execution.record_from_chain(native['records'], attempt)
        config = document(c.regular(record / 'experiment-config.json'))
        if accepted['scope'] != config['scope'] or accepted['interface'] != config['execution_interface']:
            raise _unsupported('a selected wake original changed its accepted owner')
        prefix = Path('work/execution-results') / accepted['call_id']
        for output in e.scientific_outputs(config, observed):
            mappings.append((Path(output.local_path), prefix / 'outputs' / output.name))
    return mappings


def validate_task_from_facts(job, task):
    """Validate the same owner-loaded task that is rendered and mounted.

    This is the ordinary input-binding contract, not a new acceptance authority
    or a regeneration of retained scientific instructions. No filesystem reads.
    Formal review keeps its independent exact-subject validator.
    """
    if job.get('formal_review'):return
    from . import contracts as c
    version=job.get('task_view_version')
    if type(version) is not int or version!=c.TASK_VIEW_VERSION:
        raise ValueError('Unsupported frozen scientific task view shape')
    expected_global=dict(objective='inputs/global/objective.md',
        updates=[row['path'] for row in job['global_materials'][1:]])
    parents=task.get('parents',[]) if isinstance(task,dict) else None
    if (not isinstance(task,dict) or task.get('role')!=job['role']
            or task.get('global')!=expected_global
            or 'public_root' in task
            or not isinstance(parents,list) or any(not isinstance(row,dict) for row in parents)):
        raise ValueError('Frozen scientific task changed its input binding')
    expected={row['path'] for row in job['direct_refs']}
    actual=[row.get('conclusion') for row in parents]
    if (any(not isinstance(path,str) for path in actual) or len(actual)!=len(expected) or set(actual)!=expected):
        raise ValueError('Frozen scientific task changed its exact parents')
    consultation=c.consultation_view(job)
    if task.get('consultation')!=consultation:
        raise ValueError('Frozen scientific task changed its exact consultation requester')
    if 'assessment_handoff' in job and task.get('assessment_handoff')!=job['assessment_handoff']:
        raise ValueError('Frozen scientific task changed its assessment sources')


def parent_code_bundle(root, job, *, producers, max_commits=MAX_HISTORY_CODE_COMMITS, context=None):
    """Select accepted standalone parent code, with just one expanded tree."""
    if (job.get('formal_review') or job.get('project') is not None
            or job.get('role') not in {'A', 'W', 'H'} or not producers):
        return None
    if type(max_commits) is not int or max_commits <= 0:
        raise ValueError('Parent code history limit must be a positive integer')
    from . import candidate_refs, code_versions, contracts as c, experiments as e, generic_results, history, originals
    def check():
        if context is not None:context.remaining_seconds()
    selected, seen, worker_steps = [], set(), set()
    for step in sorted(producers, reverse=True):
        check()
        if len(selected) >= max_commits:break
        producer = producers[step]
        owner, parent_job, seal = producer['owner'], producer['job'], producer['seal']
        if parent_job.get('project') is not None or seal.get('observations') is None:
            continue
        observed = history.validate_observation_original(owner, parent_job, seal, controls_only=True)
        if observed is None:continue
        if parent_job.get('role') == 'W':worker_steps.add(step)
        calls = observed.get('managed_calls', [])
        entries = []
        # Bound original reads before resolving them. Newest accepted calls win
        # the cap; the final projection restores their original call order.
        for index in range(len(calls) - 1, -1, -1):
            check()
            row = calls[index]
            if row.get('status') == 'not_submitted' or row.get('retirement') is not None:
                continue
            call_id = row['call_id']
            if (step, call_id) in seen:continue
            seen.add((step, call_id))
            proof = row['accepted']
            accepted = c.read(originals.resolve_ref(owner, dict(proof, path=proof['snapshot'])))
            check()
            if 'code_version' not in accepted:continue
            version = code_versions._version(accepted['code_version'])
            interface = accepted['interface']
            config = dict(interface['config_record'], execution_interface=interface)
            e._code_version_binding(config, accepted, source=owner)
            check()
            entry = dict(step=step, call_id=call_id, code_version=dict(version),
                commit=version['commit'], entry=version['entry'], selection=version['selection'],
                file_entry=version['selection'] == 'file', tag=f'step-{step:03d}/{call_id}',
                status=row.get('status'), candidates=[])
            entries.append((step, index, entry))
            if len(selected) + len(entries) >= max_commits:break
        if not entries:continue
        observed_ids = {row['id'] for row in observed.get('candidates', [])}
        candidates = {}
        for row in calls:
            check()
            if (row.get('status') != 'known_success' or row.get('retirement') is not None):
                continue
            registered = candidates.setdefault(row['call_id'], set())
            for declaration in generic_results.declarations(row):
                check()
                try:identity = generic_results.identity(row, declaration)
                except ValueError:continue
                if identity in observed_ids:registered.add(identity)
        # Ordinary archived candidate proofs name the exact output original;
        # published managed material paths also encode their producer and call.
        completed_calls, output_calls, snapshot_calls = {}, {}, {}
        for row in calls:
            check()
            completed = row.get('completed')
            if completed is not None:
                completed_calls.setdefault(completed.get('path'), []).append((completed, row['call_id']))
            for output in row.get('outputs', []):
                check()
                if 'path' in output:
                    output_calls.setdefault(output['path'], set()).add(row['call_id'])
                if 'snapshot' in output:
                    snapshot_calls.setdefault(output['snapshot'], set()).add(row['call_id'])
        for candidate in observed.get('candidates', []):
            check()
            evidence = candidate.get('evidence', [])
            call_ids = set()
            for proof in evidence:
                check()
                for completed, call_id in completed_calls.get(proof.get('path'), ()):
                    check()
                    if proof == completed:call_ids.add(call_id)
            names = [candidate.get('implementation')]
            names.extend(proof.get('path') for proof in evidence)
            for name in names:
                check()
                if not isinstance(name, str):continue
                parts = originals.managed_material_parts(name)
                call_ids.update(output_calls.get(name, ()))
                if parts is not None and parts[0] == step:
                    call_ids.add(parts[1])
            if not call_ids:
                for proof in evidence:
                    check()
                    matches = snapshot_calls.get(proof.get('snapshot'), set())
                    if len(matches) == 1:call_ids.update(matches)
            for call_id in call_ids:
                candidates.setdefault(call_id, set()).add(candidate['id'])
        for _, _, entry in entries:
            check()
            identities = candidates.get(entry['call_id'], ())
            entry['candidates'] = sorted(candidate_refs.origin_candidate(owner.origin_identity, identity)
                if getattr(owner, 'inherited', False) else identity for identity in identities)
        selected.extend(entries)
    if not selected:return None
    selected.sort(key=lambda item: item[:2])
    commits = [entry for _, _, entry in selected]
    candidate_versions = [entry for entry in commits if entry['candidates']]
    successful = [entry for entry in commits if entry['status'] == 'known_success']
    worker_successful = [entry for entry in successful if entry['step'] in worker_steps]
    failed = [entry for entry in commits if entry['status'] == 'known_failed']
    latest = dict((candidate_versions or worker_successful or successful or failed or commits)[-1])
    latest['path'] = f'inputs/code/{latest["entry"]}' if latest['file_entry'] else 'inputs/code'
    check()
    return dict(latest=latest, history_commits=commits, candidate_versions=candidate_versions)


def _input_rows(job):
    """A current input always requires its original, even if also listed in history."""
    from . import accepted_prefix, experiment_client
    history = {row['path']: row for row in accepted_prefix.input_rows(job)}
    current = {row['path'] for row in [*job.get('global_materials', []),
        *job.get('direct_refs', []), *job.get('direct_materials', []),
        *job.get('history', {}).get('execution_recovery_materials', []),
        *[item['material'] for item in job.get('selected_inputs', [])]]}
    # A projected parent's raw original is selected alongside conclusion.json,
    # even though its descriptor is carried in the history list.
    current.update(row['path'] for row in history.values()
                   if row.get('kind') == 'stopped_experiment_original' or
                   row.get('kind') == 'scientific_original' and row['path'].startswith('inputs/parents/'))
    # The previous assessment is stored alongside history navigation, but
    # the handoff selects its exact original, including across a fork.
    previous = job.get('assessment_handoff', {}).get('previous_a')
    if previous is not None:
        current.add(previous['original'])
    for row in experiment_client._input_rows(job):
        yield row, row['path'] not in current and history.get(row['path']) == row


def load_source_facts(root, job, work, *, target_work=None, native=None, input_policy=None,
                      policy=None, include_review=True, include_wake=True,
                      author_facts=_UNLOADED_AUTHOR, material_sources=None, context=None, review_binding=None):
    """One producer owns this operation's native, wake and author originals."""
    root, work = Path(root), Path(work)
    target = Path(target_work) if target_work is not None else work
    from . import handoff_state
    if job.get('material_refs') and 'direct_materials' not in job:
        raise _unsupported('the input owner must supply its resolved current material facts')
    producers = {} if material_sources is None else material_sources
    handoff_state.load_material_sources(root, job.get('material_refs', []), sources=producers)
    material_identities={}
    material_paths = handoff_state.material_paths(root, job, sources=producers, observed=material_identities)
    # Bind exact current input originals at the source owner, not once per Local
    # mount. Navigation pages keep their existing non-original path semantics.
    from . import originals
    projections = set()
    parent_originals = {}
    raw_parents = set()
    if job.get('direct_refs'):
        from . import accepted_budget, contracts as c, mac_input_view
        if input_policy is None:
            base = c.settings(root)
            head = accepted_budget.load(root, base=base)
            input_policy = dict(base=base, head=head,
                policy=c.settings_for_job(root, job, base=base, head=head) if policy is None else policy)
    native = _load_native_facts(root, job, native=native, input_policy=input_policy)
    if job.get('direct_refs'):
        task = originals.node_from_head(root, job['step'], head=input_policy['head'])
        for row in job['direct_refs']:
            name = originals.relative(row['path'])
            step = int(Path(name).parts[2])
            source, original = originals.load_parent_display(task, job, row, producer=producers.get(step), context=context)
            if sys.platform == 'darwin' and native['intent'].get('author_context_version') != 1:
                mac_input_view.verify_material(root, work, work / name, source, preparing=True)
            material_paths[name] = source
            raw_parents.add(source if original is None else original[0])
            if original is not None:
                projections.add(work / name)
                parent_originals[str(Path(name).with_name('scientific-original.json'))] = original
    for row, historical in _input_rows(job):
        if row['path'] in material_paths or historical:continue
        if row['path'] in parent_originals:
            raw, proof = parent_originals[row['path']]
            if (row.get('source') not in (str(raw), proof['path'])
                    or row.get('size_bytes') != proof['size_bytes']):
                raise ValueError('Parent original differs from its accepted original')
            material_paths[row['path']] = raw
            continue
        material_paths[row['path']]=originals.material_path(root,
            dict(row,source=row.get('source',str(work/originals.relative(row['path'])))))
    author = None
    if native['intent'].get('author_context_version') == 1:
        from . import accepted_budget, author_closeout, contracts as c
        proof = native['intent']['author_closeout_science_context']
        if author_facts is _UNLOADED_AUTHOR:
            if native['input_policy'] is None:
                base = c.settings(root)
                head = accepted_budget.load(root, base=base)
                native['input_policy'] = dict(base=base, head=head,
                    policy=c.settings_for_job(root, job, base=base, head=head) if policy is None else policy)
            author = author_closeout.load_science_context_facts(root, job, proof,
                input_policy=native['input_policy'])
        else:
            author = author_facts
            if (author is None or author['root'] != root or author['job'] != job
                    or author['proof'] != proof
                    or author['manifest_path'] != author_closeout._declared_ref(root, proof)):
                raise _unsupported('author facts belong to another exact context')
    elif author_facts is not _UNLOADED_AUTHOR and author_facts is not None:
        raise _unsupported('author facts have no selected context')
    facts = dict(root=root, job=job, work=work, target=target, native=native, projected_parents=projections,
        author=author, wake=_load_wake_facts(root, job, native) if include_wake else [], review_code=[],
        parent_original_paths=raw_parents, material_paths=material_paths, material_identities=material_identities,
        material_seals={step:row['seal']['materials'] for step,row in producers.items() if 'seal' in row},
        policy=policy if policy is not None else
            (native['input_policy']['policy'] if native['input_policy'] is not None else None))
    if job.get('engineering_repair'):
        from . import engineering
        facts['repair_inputs'] = engineering.verified_inputs(root, job, work, context=context)
    code_producers = {group['list_ref']['step']:producers[group['list_ref']['step']]
        for group in job.get('material_refs', [])}
    bundle = (parent_code_bundle(root, job, producers=code_producers, context=context)
        if author is None and not job.get('formal_review') else None)
    facts['parent_code_bundle'] = bundle
    facts['parent_code'] = []
    facts['parent_code_history'] = None
    if bundle is not None:
        latest = bundle['latest']
        facts['parent_code'].append((latest['step'], latest['call_id'], latest['code_version'],
            target / latest['path'], latest['file_entry']))
        facts['parent_code_history'] = dict(view_step=job['step'], destination=target / 'inputs/code.git',
            head_commit=latest['commit'], entries=[(row['step'], row['call_id'], row['code_version'])
                for row in bundle['history_commits']])
    if include_review and job.get('formal_review'):
        from . import formal_review, execution_inputs
        if review_binding is None:
            review_binding = formal_review.input_binding(root, job['formal_review'], sources=producers)
        bound = review_binding.get('compiler')
        if bound is not None and 'code_version' in bound[1]:
            ref, compiler = bound
            owner = review_binding['material_sources'][review_binding['request']['subject']['producer_step']]['job']
            call_id = execution_inputs._compiler_call_id(root, owner['step'], ref)
            facts['review_code'].append((owner['step'], call_id, compiler['code_version'],
                target / 'inputs/review/scientific-implementation.json', True))
    return facts


def wake_output(work, path):
    """Recognize only the scientific output subtree, excluding summaries and notes."""
    if not path.is_relative_to(work) or '..' in path.parts:
        return False
    parts = path.relative_to(work).parts
    return len(parts) >= 5 and parts[:2] == ('work', 'execution-results') and parts[3] == 'outputs'


def local_wake_binding(work, entry):
    if entry.kind != 'wake' or not wake_output(work, entry.destination):
        return False
    relative = entry.destination.relative_to(work / 'work/execution-results')
    return entry.source == work / 'work/retained-experiments' / relative


def wake_mappings_from_facts(facts):
    return [(source, facts['target'] / destination) for source, destination in facts['wake']]


def selected_code_from_facts(facts):
    """Select accepted code identities without reading or materializing them."""
    root, target, author = facts['root'], facts['target'], facts['author']
    selected = list(facts['review_code'])
    selected.extend(facts.get('parent_code', ()))
    history = facts.get('parent_code_history')
    if history is not None:
        spec = dict(kind='history_repo', head_commit=history['head_commit'], entries=history['entries'])
        selected.append((history['view_step'], HISTORY_CODE_CALL_ID, spec, history['destination'], False))
    if author is not None:
        for row in author['entries']:
            item = row['item']
            if 'code_version' not in item:continue
            step, call_id = row['code_identity']
            destination = root / item['display']['path']
            selected.append((step, call_id, item['code_version'],
                target / destination.relative_to(author['directory']),
                item['kind'] == 'compiler_author' or item['code_version']['selection'] == 'file'))
    return selected


def materialize_selected_code(root, selected, *, context=None, exports=None):
    """The existing export writer owns physical code acceptance and writes."""
    from . import code_versions
    mappings = []
    for step, call_id, version, destination, file_entry in selected:
        if exports is not None:exports.append((step, call_id))
        if (call_id == HISTORY_CODE_CALL_ID and isinstance(version, dict)
                and version.get('kind') == 'history_repo'):
            repo = code_versions.materialize_history_repo(root, view_step=step,
                entries=version['entries'], head_commit=version['head_commit'], context=context)
            mappings.append((repo, destination, step, call_id))
            continue
        export = code_versions.materialize(root, step=step, call_id=call_id,
            code_version=version, context=context)
        mappings.append((export / version['entry'] if file_entry else export, destination, step, call_id))
    return mappings


def selected_code_mounts(root, job, work, *, target_work=None, context=None, exports=None):
    """Independent code-selection operation; real launches pass source facts."""
    facts = load_source_facts(root, job, work, target_work=target_work,
        include_wake=False, context=context)
    return materialize_selected_code(root, selected_code_from_facts(facts), context=context, exports=exports)


def _dynamic_mountpoints(work, target, selected, *, context=None):
    """Empty mountpoints only; fixed publication roots keep their real inodes."""
    for destination, source in selected.items():
        if context is not None:context.remaining_seconds()
        destination, source = Path(destination), Path(source)
        if (not destination.is_absolute() or '..' in destination.parts
                or not destination.is_relative_to(target)):
            raise _unsupported('a selected scientific view escaped its task')
        relative = destination.relative_to(target)
        if len(relative.parts) < 3 or relative.parts[0] != 'work' or relative.parts[1] not in DYNAMIC_ROOTS:
            continue
        actual = _exact(work / relative)
        if actual == source:continue
        parent = work / 'work' / relative.parts[1]
        _identity(parent)
        for component in relative.parts[2:-1]:
            parent = _exact(parent / component)
            parent.mkdir(exist_ok=True)
            _identity(parent)
        if source.is_dir():
            actual.mkdir(exist_ok=True)
            _identity(actual)
        else:
            try:
                descriptor = os.open(actual, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError:
                if not stat.S_ISREG(actual.lstat().st_mode):
                    raise _unsupported('a selected file mountpoint changed type')
            else:
                os.close(descriptor)


def logical_original_from_facts(facts, path, *, code_mounts=()):
    """Resolve one logical name using only this lookup's accepted facts."""
    path = Path(path)
    for source, destination in wake_mappings_from_facts(facts):
        if path == destination:return source
    for step, call_id, _, destination, file_entry in facts.get('parent_code', ()):
        if (path != destination if file_entry else not path.is_relative_to(destination)):
            continue
        for source, target, owner, call in code_mounts:
            if (target, owner, call) == (destination, step, call_id):
                return source if file_entry else source / path.relative_to(destination)
    author = facts['author']
    if author is None:return None
    for row in author['entries']:
        item = row['item']
        destination = facts['target'] / (facts['root'] / item['display']['path']).relative_to(author['directory'])
        if 'code_version' in item:
            file_entry = item['kind'] == 'compiler_author' or item['code_version']['selection'] == 'file'
            if (path != destination if file_entry else not path.is_relative_to(destination)):
                continue
            step, call_id = row['code_identity']
            for source, target, owner, call in code_mounts:
                if (target, owner, call) == (destination, step, call_id):
                    return source if file_entry else source / path.relative_to(destination)
            continue
        if path == destination:
            return row['display'] if item['kind'] in {'task', 'framework'} else row['source']
    return None


def logical_original(root, job, path):
    """Independent lookup: collect once, then resolve without reopening views."""
    from . import contracts as c
    facts = load_source_facts(root, job, c.workspace(root, job['step']), include_review=False)
    selected = [item for item in selected_code_from_facts(facts)
        if item[4] and Path(path) == item[3]]
    # Directory selections may resolve any descendant; no unrelated export is
    # created merely because a host asks about another logical original.
    selected.extend(item for item in selected_code_from_facts(facts)
        if item[1] != HISTORY_CODE_CALL_ID and not item[4] and Path(path).is_relative_to(item[3]))
    code_mounts = materialize_selected_code(root, selected)
    return logical_original_from_facts(facts, path, code_mounts=code_mounts)


def _published_input_mappings(input_mappings, *, root, target, sources, inventory):
    """Project prior sealed publications to ordinary directory mounts."""
    from . import originals
    selected=dict(input_mappings)
    parents=target/'inputs/parents'
    descendant_counts=Counter()
    for path in selected:
        if not path.is_relative_to(parents):continue
        parts=path.relative_to(parents).parts
        if len(parts)>=2:descendant_counts[parents.joinpath(*parts[:2])]+=1
        if len(parts)>=4:descendant_counts[parents.joinpath(*parts[:4])]+=1
    replacements={}
    for step, rows in sources.get('material_seals',{}).items():
        workspace=root/'project/nodes'/f'{step:03d}'
        parent=parents/f'{step:03d}'
        artifacts=workspace/'artifacts'
        retained=workspace/'work/retained-experiments'
        authored={};calls={}
        for row in rows:
            physical=root/row['source']
            logical=target/row['path']
            if physical.is_relative_to(artifacts) and logical==parent/'artifacts'/physical.relative_to(artifacts):
                authored[logical]=physical
            else:
                call=originals.managed_material_parts(row['path'])
                if call is None or call[0]!=step:continue
                _,call_id,name=call
                if (physical==retained/call_id/'outputs'/name
                        and logical==parent/'experiments'/call_id/'outputs'/name):
                    calls.setdefault(call_id,{})[logical]=physical

        def selected_root(destination, members):
            return (bool(members) and descendant_counts[destination]==len(members)
                and all(selected.get(path)==src for path,src in members.items()))

        if selected_root(parent/'artifacts',authored) and _published_directory(artifacts,inventory):
            replacements[parent/'artifacts']=(artifacts,authored)
        verified={call:members for call,members in calls.items()
            if selected_root(parent/'experiments'/call/'outputs',members)
            and _complete_output_tree(retained/call/'outputs', members.values(), inventory)}
        if not verified:continue
        members={path:src for group in verified.values() for path,src in group.items()}
        if selected_root(parent/'experiments',members) and _published_call_root(retained,verified,inventory):
            replacements[parent/'experiments']=(retained,members)
        else:
            for call,group in verified.items():
                outputs=retained/call/'outputs'
                if _published_directory(outputs,inventory):
                    replacements[parent/'experiments'/call/'outputs']=(outputs,group)
    consumed={path for _, members in replacements.values() for path in members}
    return [(path,src) for path,src in input_mappings if path not in consumed]+[
        (path,src) for path,(src,_) in replacements.items()]


def _complete_output_tree(root, files, inventory):
    # A failed collection can leave extra, unsealed entries. Only enumerate
    # direct children of directories named by the sealed files.
    if not _published_directory(root, inventory):
        return False
    children = {}
    for path in files:
        while path != root:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    try:
        for directory in sorted(children, key=lambda path: len(path.parts)):
            expected = children[directory]
            with os.scandir(directory) as entries:
                for entry in entries:
                    inventory.check()
                    if entry.name not in expected:
                        return False
                    if Path(entry.path) in children:
                        if not entry.is_dir(follow_symlinks=False):
                            return False
                    elif not entry.is_file(follow_symlinks=False):
                        return False
                    expected.remove(entry.name)
            if expected:
                return False
    except OSError:
        return False
    return True


def _published_directory(path, inventory):
    inventory.check()
    try:
        return _exact(path).is_dir()
    except (OSError, ValueError):
        return False


def _published_call_root(root, verified, inventory):
    """Check call and output roots without scanning the published file trees."""
    if not _published_directory(root,inventory):return False
    try:
        names=set()
        with os.scandir(root) as entries:
            for entry in entries:
                inventory.check()
                if entry.name not in verified or not entry.is_dir(follow_symlinks=False):return False
                names.add(entry.name)
        if names!=verified.keys():return False
        for call in sorted(names):
            inventory.check()
            with os.scandir(root/call) as entries:
                output=next(entries,None)
                if (output is None or output.name!='outputs'
                        or not output.is_dir(follow_symlinks=False) or next(entries,None) is not None):
                    return False
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class InputBinding:
    """Logical input declaration, never a recursive host read grant."""
    destination: Path
    source: Path
    kind: str

    @property
    def historical(self):
        return self.kind in {'history_prefix', 'navigation'}


def input_plan_from_facts(sources, *, code_mounts):
    """Project accepted sources without creating exports, links or mountpoints.

    Keep a history prefix distinct from an ordinary directory. Its physical
    root can grow beyond the count and cutoff in the accepted job.
    """
    from . import accepted_prefix, contracts as c, originals
    root, work, target = sources['root'], sources['work'], sources['target']
    job = sources['job']
    bindings = {}

    def bind(destination, source, kind):
        destination, source = Path(destination), Path(source)
        if '..' in destination.parts or not destination.is_relative_to(target) or destination == target:
            raise _unsupported('a selected scientific view escaped its task')
        entry = InputBinding(destination, source, kind)
        if bindings.setdefault(destination, entry) != entry:
            raise _unsupported('a declared logical input has ambiguous sources')

    if not job.get('formal_review'):
        public = accepted_prefix.visibility(root, accepted_prefix.for_job(job))
        bind(target / 'inputs/history', public, 'history_prefix')
    # The validated author manifest supplies its own scientific display
    # for task materials. Never merge a raw and projected copy at one name.
    if sources['author'] is None:
        for item, historical in _input_rows(job):
            logical = originals.relative(item['path'])
            source = sources['material_paths'].get(logical)
            if source is None:
                if not historical:
                    raise _unsupported('missing accepted material source')
                source = item.get('source', work / logical)
            bind(target / logical, source, 'navigation' if historical else 'material')
    if job.get('engineering_repair'):
        for path, original in sources['repair_inputs'].items():
            bind(target / path, original, 'repair')
    if job.get('delivery_sources', {}).get('catalogue'):
        bind(target / 'inputs/delivery-candidates.json',
             c.regular(work / 'inputs/delivery-candidates.json'), 'catalogue')
    for source, destination in wake_mappings_from_facts(sources):
        bind(destination, source, 'wake')
    author = sources['author']
    if author is not None:
        for row in author['entries']:
            item = row['item']
            if 'code_version' in item:continue
            display = root / item['display']['path']
            source = row['display'] if item['kind'] in {'task', 'framework'} else row['source']
            bind(target / display.relative_to(author['directory']), source, 'author')
    selected = selected_code_from_facts(sources)
    if [(dest, step, call) for _, dest, step, call in code_mounts] != [
            (dest, step, call) for step, call, _, dest, _ in selected]:
        raise _unsupported('selected code mounts belong to another task or namespace')
    for source, destination, _, call in code_mounts:
        bind(destination, source, 'code_history' if call == HISTORY_CODE_CALL_ID else 'code')
    return tuple(bindings.values())


def _load_mount_facts(root, job, work, *, target_work=None, mounts=(), private=False,
                     include_skills=True, context=None, selected_code=None, source_facts=None,
                     protect_metadata=False, protected_paths=(), protect_external_hardlinks=False,
                     protected_sources=(), protected_identities=(), protected_holders=(),
                     metadata_exclude=(), output_artifacts=None, writable_output_mounts=()):
    """Produce exact source and live metadata facts for one final mount seam.

    Explicit readonly (source,target) mappings override the default same target.
    Private canonical roots are only appropriate to the full-host generic outer;
    mapped scientific namespaces must leave private=False. Dedicated writers
    prepare roots, exports and empty mountpoints before the final inventory.
    """
    work, root = _exact(work), _exact(root)
    target = Path(target_work) if target_work is not None else work
    sources = (load_source_facts(root, job, work, target_work=target, context=context)
        if source_facts is None else source_facts)
    if (sources['root'], sources['job'], sources['work'], sources['target']) != (root, job, work, target):
        raise _unsupported('source facts belong to another task or namespace')
    binding=_load_dynamic_binding(root, work)
    mappings = {}
    for name in DYNAMIC_ROOTS:
        mappings[str(target / 'work' / name)] = work / 'work' / name
    launcher=sources['native'].get('experiment_launcher')
    if launcher is not None:
        launcher=_exact(launcher)
        if launcher!=work/EXPERIMENT_BIN/'exp' or not stat.S_ISREG(launcher.lstat().st_mode):
            raise _unsupported('experiment launcher belongs to another task')
        mappings[str(target/EXPERIMENT_BIN)]=launcher.parent
    skill_mounts = []
    if include_skills:
        from . import skill_supply
        skill_mounts = (skill_supply.native_mounts(root, job) if sources['policy'] is None else
            skill_supply.native_mounts_from_policy(root, job, policy=sources['policy']))
        for source, destination in skill_mounts:
            destination = Path(destination)
            if destination.is_relative_to(work):
                destination = target / destination.relative_to(work)
            mappings[str(destination)] = Path(source)
    # Additional protection is opt-in at Pi's final namespace boundary. Generic
    # consumers retain their existing mount and original-loading semantics.
    inherited_sources=list(mappings.values())
    protected_sources=list(protected_sources)
    for source in protected_paths:
        source = _exact(source)
        if not source.is_relative_to(work):
            raise _unsupported('explicit workspace protection escaped the assigned workspace')
        mappings[str(target / source.relative_to(work))] = source
        protected_sources.append(source)
    for source, destination in mounts:
        if Path(destination) != target / 'inputs':
            mappings[str(destination)] = Path(source)
        protected_sources.append(Path(source))
    from . import contracts as c
    code_mounts = (materialize_selected_code(root, selected_code_from_facts(sources), context=context)
        if selected_code is None else selected_code)
    plan = input_plan_from_facts(sources, code_mounts=code_mounts)
    declared = {str(entry.destination): entry.source for entry in plan}
    mappings.update(declared)
    protected_sources.extend(entry.source for entry in plan if not entry.historical)
    if private:
        # A current original may also be a history or Author input. Keep
        # its physical name read-only alongside logical and hardlink aliases.
        originals = {target / row['path'] for row in job.get('history', {}).get('inputs', ())
                     if row.get('kind') in {'scientific_original', 'stopped_experiment_original'}}
        canonical = {entry.source for entry in plan if entry.historical
                     or entry.destination in originals
                     or (entry.destination.name == 'scientific-original.json'
                         and entry.destination.parent.parent in (target/'inputs/parents', target/'inputs/context'))}
        canonical.update(sources.get('parent_original_paths', ()))
        protected_sources.extend(sources.get('parent_original_paths', ()))
        for source in sorted(canonical, key=str):
            mappings[str(source)] = source
    # Trusted launchers already verify exact accepted source identities. Their
    # explicit file mappings take priority at this same final overlay seam.
    for source, destination in mounts:
        if Path(destination) != target / 'inputs':
            mappings[str(destination)] = Path(source)
            if str(destination) in declared:declared[str(destination)] = Path(source)
    project_overlap(task_project(job), [(source, Path(destination)) for destination, source in mappings.items()])
    _dynamic_mountpoints(work, target, declared, context=context)
    inventory = _Inventory(context)
    host_aliases=[]
    if private:
        host_aliases,binding=_host_aliases(root,work,inventory,job,sources['native']['record'],binding)
    if protected_holders:binding=_pin_holders(root,work,protected_holders)
    protected = set(protected_identities)
    for path in host_aliases:
        inventory.check();info=path.lstat()
        if stat.S_ISREG(info.st_mode):protected.add((info.st_dev,info.st_ino))
    output_backings=[Path(source) for source,_ in writable_output_mounts]
    if output_artifacts is not None:output_backings.append(Path(output_artifacts))
    strict=set(protected)
    explicit=set(map(Path,protected_sources))
    skill_binding=job.get('skill_binding') or {}
    skill_roots=({Path(skill_binding['root'])/item for item in skill_binding.get('items',[])}
        if protect_external_hardlinks else set())
    accepted_identities=sources.get('material_identities',{})
    for source in dict.fromkeys([*inherited_sources,*protected_sources]):
        if source in accepted_identities:
            identity=accepted_identities[source]
            protected.add(identity);strict.add(identity)
            continue
        source=_exact(source)
        # Opt-in source validation at the actual effect boundary. Never follow
        # selected resources into unrelated/auth/writable trees, including when
        # Local deliberately excludes native instruction loading.
        inventory.reject_links=protect_external_hardlinks and source in skill_roots
        for path,identity in inventory.walk(source):
            protected.add(identity)
            if source in explicit or not any(path.is_relative_to(backing) for backing in output_backings):
                strict.add(identity)
    inventory.reject_links = False
    inventory.protect_metadata = protect_metadata
    inventory.observe_links = protect_external_hardlinks
    workspace_files = list(inventory.walk(work))
    for path, identity in workspace_files:
        if any(path.is_relative_to(Path(base)) for base in protected_paths):
            protected.add(identity);strict.add(identity)
    if protect_external_hardlinks:
        links = {}
        for path, identity in workspace_files:
            inventory.context.remaining_seconds()
            names, counts = links.setdefault(identity, (set(), set()))
            names.add(path); counts.add(inventory.link_facts[path])
        for identity, (names, counts) in links.items():
            if len(counts) != 1 or next(iter(counts)) < len(names):
                raise _unsupported('workspace hardlink facts changed during launch inventory')
            if next(iter(counts)) > len(names):
                protected.add(identity);strict.add(identity)
    if protect_metadata:
        metadata = set(inventory.metadata)
        for path, identity in workspace_files:
            inventory.context.remaining_seconds()
            if any(parent in metadata for parent in (path, *path.parents)):
                protected.add(identity);strict.add(identity)
        for path in metadata:
            if any(path.is_relative_to(base) for base in metadata_exclude):continue
            destination=str(target/path.relative_to(work))
            if not any(Path(destination).is_relative_to(Path(base)) for base in mappings):
                mappings[destination]=path
    # Recheck every exact entry before handing the plan to Popen. A disappearing
    # or replaced alias fails closed, never silently drops its protection.
    readonly_paths=[path for path in inventory.metadata
        if not any(path.is_relative_to(base) for base in metadata_exclude)]
    for path, identity in workspace_files:
        info = path.stat(follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != identity or not stat.S_ISREG(info.st_mode)
                or protect_external_hardlinks and info.st_nlink != inventory.link_facts[path]):
            if protect_external_hardlinks:
                mismatch = ('file_type_changed' if not stat.S_ISREG(info.st_mode) else
                    'inode_changed' if (info.st_dev, info.st_ino) != identity else 'link_count_changed')
                _record_alias_mismatch(sources, path, mismatch=mismatch,
                    was_protected=identity in protected,
                    now_protected=(info.st_dev, info.st_ino) in protected)
            raise _unsupported('workspace alias changed during launch inventory')
        if identity in protected:
            if not output_backings or identity in strict:readonly_paths.append(path)
            if any(path.is_relative_to(base) for base in metadata_exclude):continue
            destination = str(target / path.relative_to(work))
            if Path(destination).is_relative_to(target / 'inputs') and destination not in declared:
                continue
            if not any(Path(destination).is_relative_to(Path(base)) for base in mappings):
                mappings[destination] = path
    if protect_metadata:
        for path, identity in inventory.directory_facts.items():
            inventory.context.remaining_seconds()
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                raise _unsupported('workspace directory changed during launch inventory')
    if private:
        for path in host_aliases:
            if path != work / 'inputs':mappings[str(path)]=path
        for name in ('host-history/objects', 'project/global', 'source-provenance/originals',
                'host-runtime/fork'):
            path = root / name
            if path.exists():
                mappings[str(path)] = _exact(path)
    c.regular(_exact(_binding(root,work)))
    _observe_dynamic_binding(root,work,binding)
    input_mappings = [(Path(destination), source) for destination, source in mappings.items()
        if Path(destination).is_relative_to(target / 'inputs')]
    if input_mappings:_exact(work / 'inputs').mkdir(exist_ok=True)
    input_mappings = _published_input_mappings(input_mappings,root=root,target=target,
        sources=sources,inventory=inventory)
    project_aliases = (_project_readonly_aliases(job.get('project'), work, target, mappings, context=context,
        output_artifacts=output_artifacts,readonly_paths=readonly_paths)
        if job.get('role') == 'W' else [])
    for backing,destination in writable_output_mounts:
        for path in readonly_paths:
            if path.is_relative_to(backing):
                project_aliases.append((path,Path(destination)/path.relative_to(backing)))
    if context is not None:context.remaining_seconds()
    return dict(root=root, job=job, work=work, target=target, sources=sources,
        mappings=mappings, input_mappings=input_mappings, project_aliases=project_aliases,
        code_mounts=code_mounts)


def load_mount_facts(root, job, work, *, target_work=None, mounts=(), private=False,
                     include_skills=True, context=None, selected_code=None, source_facts=None):
    """Existing shared producer contract; no Pi opt-ins for other consumers."""
    return _load_mount_facts(root, job, work, target_work=target_work, mounts=mounts,
        private=private, include_skills=include_skills, context=context,
        selected_code=selected_code, source_facts=source_facts)


def load_pi_mount_facts(root, job, work, *, protected_paths, source_facts,
                        selected_code, context=None, mounts=(), protected_sources=(),
                        protected_identities=(), protected_holders=(), metadata_exclude=(),
                        output_artifacts=None, writable_output_mounts=()):
    """Pi opts into protection in the SAME bounded workspace inventory.

    No extra tree scan or provider-name branch in a generic consumer. Accepted
    output bind aliases retain fresh writes; explicit provenance still wins.
    """
    if source_facts is None or selected_code is None:
        raise _unsupported('Pi requires the operation owner\'s source and selected-code facts')
    return _load_mount_facts(root, job, work, private=False, include_skills=False,
        context=context, mounts=mounts, selected_code=selected_code, source_facts=source_facts,
        protect_metadata=True, protected_paths=protected_paths, protect_external_hardlinks=True,
        protected_sources=protected_sources,protected_identities=protected_identities,
        protected_holders=protected_holders,metadata_exclude=metadata_exclude,
        output_artifacts=output_artifacts,writable_output_mounts=writable_output_mounts)


def mount_arguments_from_facts(facts, *, include_inputs=True):
    """Pure final readonly argv projection; no original or metadata is read."""
    mappings, target = facts['mappings'], facts['target']
    arguments = []
    inputs = target / 'inputs'
    input_mappings = facts['input_mappings']
    for destination, source in mappings.items():
        if Path(destination).is_relative_to(inputs):continue
        arguments.extend(['--ro-bind', str(source), destination])
    # Build missing logical mountpoints only in this namespace. Freezing this
    # inputs tree leaves the already-bound dynamic publication roots intact.
    if input_mappings:
        arguments.extend(['--tmpfs', str(inputs)])
        selected = input_mappings if include_inputs else ()
        directories = {parent for destination, _ in selected for parent in destination.parents
            if parent != inputs and parent.is_relative_to(inputs)}
        for directory in sorted(directories, key=lambda path: (len(path.parts), str(path))):
            arguments.extend(['--dir', str(directory)])
        for destination, source in sorted(selected, key=lambda item: len(item[0].parts)):
            arguments.extend(['--ro-bind', str(source), str(destination)])
        arguments.extend(['--remount-ro', str(inputs)])
    for source, destination in facts['project_aliases']:
        arguments.extend(['--ro-bind', str(source), str(destination)])
    return arguments


def mount_arguments(root, job, work, *, target_work=None, mounts=(), private=False,
                    include_skills=True, context=None, selected_code=None):
    """Independent mount operation, with one producer and a pure argv consumer."""
    facts = load_mount_facts(root, job, work, target_work=target_work, mounts=mounts,
        private=private, include_skills=include_skills, context=context, selected_code=selected_code)
    return mount_arguments_from_facts(facts)


def _probe(program, generation, timeout):
    with tempfile.TemporaryDirectory(prefix='scid-readonly-probe-') as temporary:
        base = Path(temporary); protected = base / 'input'; protected.write_text('original')
        source = ('import os,pathlib,pty,sys; p=pathlib.Path(sys.argv[1]); '
            'exec("for action in (lambda: p.chmod(0o600), lambda: p.write_text(\'changed\')):\\n'
            ' try: action()\\n except OSError: pass\\n else: raise SystemExit(31)"); '
            '(p.parent/"writable").write_text("ok"); '
            'master,slave=pty.openpty(); os.close(master); os.close(slave)')
        try:
            controls = [program, '--unshare-user', '--die-with-parent', '--bind', '/', '/',
                '--dev', '/dev', '--ro-bind', str(protected), str(protected)]
            command = _BwrapCommand([*controls, '--', sys.executable, '-I', '-c', source, str(protected)],
                command_index=len(controls))
            with popen_arguments(command) as (argv, pass_fds):
                result = subprocess.run(argv, pass_fds=pass_fds,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise _unsupported('Linux readonly mount capability probe failed') from error
        if result.returncode or protected.read_text() != 'original' or not (base / 'writable').exists():
            raise _unsupported('Linux user/mount namespaces cannot enforce readonly inputs')
    return program


@contextmanager
def capability_scope(descriptor):
    """Use an inherited anonymous proof slot only for this runner's lifetime.

    Nothing is preflighted here. The first real launch still proves capability
    within its existing deadline, then later sibling runners may reuse it.
    """
    global _CAPABILITY_SCOPE
    previous = _CAPABILITY_SCOPE
    try:
        _CAPABILITY_SCOPE = None
        if descriptor is not None:
            try:
                os.set_inheritable(descriptor, False)
                owner = os.getppid()
                start = Path(f'/proc/{owner}/stat').read_text().rsplit(')', 1)[1].split()[19]
                _CAPABILITY_SCOPE = (descriptor, owner, start)
            except (OSError, IndexError, ValueError):pass
        yield
    finally:
        _CAPABILITY_SCOPE = previous
        if descriptor is not None:
            try:os.close(descriptor)
            except OSError:pass


def _capability_key(program):
    """Fresh execution context; missing identity disables reuse, not probing."""
    try:
        def generation(path):
            path = Path(path).resolve(strict=True)
            info = path.stat()
            return (str(path), info.st_dev, info.st_ino, info.st_mode,
                info.st_uid, info.st_gid, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
        def optional(path):
            try:return Path(path).read_text().strip()
            except OSError as error:return ('unavailable', error.errno)
        fields = ('Uid:', 'Gid:', 'CapInh:', 'CapPrm:', 'CapEff:', 'CapBnd:',
            'CapAmb:', 'NoNewPrivs:', 'Seccomp:', 'Seccomp_filters:')
        status = tuple(line for line in Path('/proc/self/status').read_text().splitlines()
            if line.startswith(fields))
        owner = _CAPABILITY_SCOPE[1:] if _CAPABILITY_SCOPE is not None else (os.getpid(),)
        facts = (owner, Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            os.getresuid(), os.getresgid(), os.getgroups(), status,
            tuple(os.readlink(f'/proc/self/ns/{name}') for name in ('user', 'mnt', 'pid')),
            optional('/proc/self/attr/current'),
            tuple(optional(path) for path in ('/proc/sys/user/max_user_namespaces',
                '/proc/sys/kernel/unprivileged_userns_clone',
                '/proc/sys/kernel/apparmor_restrict_unprivileged_userns')),
            generation(program), generation(sys.executable))
        return json.dumps(facts, separators=(',', ':')).encode()
    except (OSError, ValueError):
        return None


def ensure_capability(*, context=None):
    """Actually exercise the kernel mount capability before a model submission."""
    if sys.platform != 'linux':
        raise _unsupported('Linux readonly mounts are required')
    program = shutil.which('bwrap')
    if program is None:
        raise _unsupported('bwrap is unavailable')
    program = str(Path(program).resolve(strict=True))
    key = _capability_key(program)
    reusable = key is not None and key in _CAPABILITIES
    if key is not None and not reusable and _CAPABILITY_SCOPE is not None:
        try:reusable = os.pread(_CAPABILITY_SCOPE[0], 16385, 0) == key
        except OSError:pass
    if not reusable:
        timeout = min(10, context.remaining_seconds()) if context is not None else 10
        _probe(program,key,timeout)
        # Do not retain success across a context/binary change during the probe.
        if key is not None and key == _capability_key(program):
            _CAPABILITIES.add(key)
            if _CAPABILITY_SCOPE is not None and len(key) <= 16384:
                try:
                    if os.pwrite(_CAPABILITY_SCOPE[0], key, 0) == len(key):
                        os.ftruncate(_CAPABILITY_SCOPE[0], len(key))
                except OSError:pass
    if context is not None:context.remaining_seconds()
    return program


def load_wrap_facts(root, job, work, *, context=None, selected_code=None,
                    source_facts=None, policy=None):
    """Produce one full-host namespace using dedicated preparation writers."""
    root, work = Path(root), Path(work)
    program = ensure_capability(context=context)
    holder, ancestors = _private_git_arguments(root)
    # The outer namespace starts with a writable host bind. Keep the framework
    # venv read-only even under a native writable root such as /tmp.
    from .experiment_client import venv_root
    venv = venv_root()
    runtime = [] if venv is None else ['--ro-bind', str(venv), str(venv)]
    sources = (load_source_facts(root, job, work, policy=policy, context=context)
        if source_facts is None else source_facts)
    project = job.get('project')
    project_mounts, worker_policy = [], None
    if project is not None and job.get('formal_review'):
        # The full-host wrapper starts with --bind / /. Omission alone
        # would leave the physical base writable through its original name.
        base = _exact(project['base_root'])
        project_mounts = ['--tmpfs', str(base), '--remount-ro', str(base)]
    elif project is not None:
        from . import contracts as c, native_execution
        settings = (sources['native']['input_policy']['policy']
            if policy is None and sources['native']['input_policy'] is not None else policy)
        if settings is None:settings = c.settings(root, job)
        if settings.get('project') != project:
            raise _unsupported('project namespace differs from its frozen job')
        if sources['policy'] is None:sources = dict(sources, policy=settings)
        projected = native_execution.project_policy(settings)
        worker = job.get('role') == 'W'
        if worker:
            worker_policy = dict(projected,
                writable_roots=[str(path) for path in project_targets(project, writable=True)])
        project_mounts = project_arguments(project, work, artifacts=work/'artifacts', writable=worker, context=context)
    workspace = workspace_arguments(root, work)
    mounts = load_mount_facts(root, job, work, private=True, context=context,
        selected_code=selected_code, source_facts=sources)
    return dict(program=program, holder=holder, ancestors=ancestors, runtime=runtime, workspace=workspace,
        project_mounts=project_mounts, worker_policy=worker_policy, mounts=mounts)


def wrap_from_facts(facts, argv, *, include_inputs=True):
    """Pure native argv assembly from this launch's freshly produced plan."""
    if facts['worker_policy'] is not None:
        from . import native_execution
        declaration = 'sandbox_workspace_write='+native_execution._toml(facts['worker_policy'])
        if not any(argument == declaration and argv[index-1] == '-c'
                for index, argument in enumerate(argv) if index):
            argv = list(argv)
            position = argv.index('resume') if 'resume' in argv else len(argv)-1
            argv[position:position] = ['-c', declaration]
    program, holder = facts['program'], facts['holder']
    controls = [program, '--unshare-user', '--unshare-pid', '--die-with-parent', '--bind', '/', '/', '--proc', '/proc',
        '--dev', '/dev',
        *facts['ancestors'], *facts.get('runtime', ()), *facts['workspace'], *facts['project_mounts'],
        *mount_arguments_from_facts(facts['mounts'], include_inputs=include_inputs),
        '--ro-bind', str(holder), str(holder)]
    return _BwrapCommand([*controls, '--', *argv], command_index=len(controls))


def wrap(root, job, work, argv, *, context=None, selected_code=None):
    """Independent full-host launch-plan operation, including opaque argv."""
    return wrap_from_facts(load_wrap_facts(root, job, work, context=context,
        selected_code=selected_code), argv)


def _private_git_arguments(root):
    """Prepare the planned holder and pin every renameable ancestor mount."""
    try:
        root = _exact(root)
        for directory in (root, *root.parents):
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise _unsupported('private code requires ordinary directory ancestors')
        holder = root / 'host-runtime/code-versions'
        for directory in (holder.parent, holder):
            _exact(directory).mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise _unsupported('private code requires an ordinary directory holder')
    except OSError as error:
        raise _unsupported('private code directory is missing or not ordinary') from error
    arguments = []
    for directory in reversed(holder.parents):
        if directory != Path('/'):
            arguments.extend(['--bind', str(directory), str(directory)])
    return holder, arguments
