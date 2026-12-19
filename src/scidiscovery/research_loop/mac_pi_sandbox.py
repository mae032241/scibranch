"""macOS Pi process policy. Only the trusted launcher constructs path parameters."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess

from . import pi_namespace as namespace


@dataclass(frozen=True)
class Runtime:
    launcher: Path
    node: Path
    installation: Path
    libraries: tuple[Path, ...]
    tools: tuple[Path, ...]
    aliases: tuple[Path, ...] = ()
    tls_files: tuple[Path, ...] = ()

    def environment(self, *, agent, scratch):
        """Use local Pi auth, but keep shell startup files and temporary writes private."""
        return dict(HOME=str(scratch), TMPDIR=str(scratch), PI_CODING_AGENT_DIR=str(agent),
                    PATH=f'{self.node.parent}:{self.tools[0].parent}:/usr/bin:/bin:/usr/sbin:/sbin',
                    LANG='en_US.UTF-8', PI_OFFLINE='1', PI_SKIP_VERSION_CHECK='1')


def _library_aliases(libraries, opt):
    """dyld traverses Homebrew opt links and versioned install names before the real file."""
    directories = {path.parent for path in libraries}
    kegs = {directory.parent for directory in directories}
    aliases = {link for link in opt.iterdir() if link.is_symlink() and link.resolve() in kegs}
    for directory in directories:
        for link in directory.glob('*.dylib'):
            if link.is_symlink() and link.resolve() in libraries:
                aliases.add(link)
    return tuple(sorted(aliases))


def _tls_files(libraries, etc):
    """Grant only the matching Homebrew OpenSSL configuration and public CA bundle."""
    files = set()
    for library in libraries:
        if not library.name.startswith('libcrypto.'):
            continue
        formula = library.parents[2].name
        if formula.split('@')[0] != 'openssl':
            continue
        config = etc/formula/'openssl.cnf'
        files.add(namespace._ordinary(config, directory=False))
        bundle = etc/formula/'cert.pem'
        if bundle.exists():
            target = bundle.resolve(strict=True)
            if target not in (bundle, etc/'ca-certificates/cert.pem'):
                raise ValueError('Unsupported OpenSSL certificate bundle location')
            files.update((bundle, target))
    return tuple(sorted(files))


def installed(launcher='pi', *, timeout=5):
    """Resolve the Homebrew wrapper and the libraries loaded by this Node binary."""
    def program(name):
        found = shutil.which(name)
        if not found:
            raise ValueError('Missing native Pi runtime executable')
        return Path(found).resolve(strict=True)

    pi, node = program(launcher), program('node')
    installation = pi.parent.parent
    if (pi.name != 'pi' or pi.parent.name != 'bin' or installation.parent.name != 'pi-coding-agent'
            or not (installation / 'libexec/bin/pi').resolve(strict=True).is_relative_to(installation)):
        raise ValueError('Unsupported Pi installation layout')
    tools = tuple(namespace._ordinary(namespace.agent_directory()/'bin'/name, directory=False)
                  for name in ('fd', 'rg'))
    if not all(os.access(p, os.X_OK) for p in tools):
        raise ValueError('Unavailable Pi search helpers')
    output = subprocess.check_output([node, '-p', 'JSON.stringify(process.report.getReport().sharedObjects)'],
        env={'PATH': '/usr/bin:/bin'}, cwd='/', timeout=timeout)
    libraries = set()
    for value in json.loads(output):
        path = Path(value)
        if path == node or path.is_relative_to('/System') or path.is_relative_to('/usr/lib'):
            continue
        if path.suffix != '.dylib' or not path.is_absolute():
            raise ValueError('Unrecognized Node runtime dependency')
        libraries.add(path.resolve(strict=True))
    opt = installation.parents[2] / 'opt'
    return Runtime(pi, node, installation, tuple(sorted(libraries)), tools,
                   _library_aliases(libraries, opt), _tls_files(libraries, opt.parent/'etc'))


_BASE = """(version 1)
(deny default)
; Apple's loader needs an openat root and platform-specific shared cache access.
(import "dyld-support.sb")
(allow process-exec process-fork sysctl-read file-map-executable)
(allow signal (target self))
(allow file-read* (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/usr/bin") (subpath "/bin") (subpath "/usr/sbin") (subpath "/sbin")
    (subpath "/private/etc/ssl") (literal "/private/etc/hosts") (literal "/private/etc/resolv.conf")
    (literal "/private/etc/localtime") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-write* (literal "/dev/null") (literal "/dev/zero"))
(allow mach-lookup (global-name "com.apple.system.logger")
    (global-name "com.apple.system.notification_center") (global-name "com.apple.system.opendirectoryd.libinfo")
    (global-name "com.apple.SystemConfiguration.configd") (global-name "com.apple.trustd.agent"))
"""


def prefix(runtime, *, agent, scratch, read, write, protected, network):
    """Build Seatbelt argv. Never interpolate filesystem names into policy source."""
    if type(network) is not bool:
        raise ValueError('Pi requires an explicit network policy')
    agent = namespace._ordinary(agent, directory=True)
    scratch = namespace._ordinary(scratch, directory=True)
    if any(namespace.overlaps(agent, path) for path in (scratch, *read, *write)):
        raise ValueError('Pi agent directory overlaps workspace permissions')
    files = {agent/name for name in ('auth.json', 'settings.json', 'models.json')}
    locks = {agent/name for name in ('auth.json.lock', 'settings.json.lock')}
    for path in files:
        if os.path.lexists(path):
            namespace._ordinary(path, directory=False)
    for path in locks:
        if os.path.lexists(path):
            namespace._ordinary(path, directory=True)
    readable = {*read, runtime.installation, runtime.node, *runtime.libraries, *runtime.tools}
    writable = {*write, scratch}
    paths = readable | writable | set(protected) | files | locks
    if any(not p.is_absolute() or p == Path('/') or '..' in p.parts or p.resolve() != p for p in paths):
        raise ValueError('Pi grants require canonical paths')
    # Node lstat/realpath needs each ancestor, never a listing of its children.
    # Only read the link itself. Its resolved library already has a separate
    # grant. A recursive grant on an opt alias would expose a complete keg.
    aliases = set(runtime.aliases) | set(runtime.tls_files)
    paths.update(aliases)
    parents = {parent for path in paths for parent in path.parents}
    names = {path: f'P{i}' for i, path in enumerate(sorted(paths | parents))}
    rules = [_BASE]
    if network:
        rules.append('(allow network*)')

    def rule(operation, paths, kind='literal'):
        if paths:
            filters = ' '.join(f'({kind} (param "{names[p]}"))' for p in sorted(paths))
            rules.append(f'({operation} {filters})')

    rule('allow file-read-metadata', parents)
    rule('allow file-read*', readable, 'subpath')
    rule('allow file-read*', files | aliases)
    rule('allow file-read* file-write*', locks)
    rule('allow file-read* file-write*', writable, 'subpath')
    rule('deny file-write-unlink', writable)
    rule('deny file-write*', protected, 'subpath')
    return ['/usr/bin/sandbox-exec', *(f'-D{name}={path}' for path, name in names.items()),
            '-p', '\n'.join(rules)]


def wrap_from_facts(facts, argv):
    """Keep the host RPC bridge outside Seatbelt. Only it owns the private inbox."""
    command = namespace.rpc_command(facts, argv, readonly_sources=facts['readonly_sources'])
    index = len(facts['rpc_prefix'])
    command[index:index] = ['--mac-seatbelt', json.dumps(facts['sandbox'], separators=(',', ':'))]
    # Never import bridge code from the writable task or inherited PYTHONPATH.
    command.insert(1, '-I')
    return command


def transport_launcher(argv):
    """Consume host controls before parsing Pi argv. Never pass them to the CLI."""
    if len(argv) < 3 or argv[0] != '--mac-seatbelt':
        raise ValueError('Missing macOS Pi sandbox')
    sandbox = json.loads(argv[1])
    if not isinstance(sandbox, dict) or set(sandbox) != {'prefix', 'env', 'launcher'}:
        raise ValueError('Invalid macOS Pi sandbox declaration')
    prefix_args = sandbox['prefix']
    if (not isinstance(prefix_args, list) or len(prefix_args) < 3
            or prefix_args[0] != '/usr/bin/sandbox-exec' or prefix_args[-2] != '-p'
            or any(not item.startswith('-D') for item in prefix_args[1:-2])):
        raise ValueError('Invalid macOS Pi sandbox')

    def launch(child, **options):
        if child[0] != sandbox['launcher']:
            raise ValueError('Pi launcher changed before sandbox startup')
        return subprocess.Popen([*prefix_args, *child], env=sandbox['env'], **options)

    return argv[2:], launch
