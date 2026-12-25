"""Compile one native input view to a process-local Codex permission profile."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess

from . import experiment_client, mac_input_view, shared_input_views as views
from .backends import MetadataPreflightError, _preflight_reason, _toml
from .experiments import UnsupportedExecution
from .mac_paths import collision_key
from .native_app_server import NATIVE_PROFILE as PROFILE


def permission_flags(work, targets, plan, *, executable, network, skills=()):
    """Serialize exact grants only. No user configuration or shell interpolation."""
    work = views._exact(work)
    binary = views._exact(executable)
    if type(network) is not bool or not stat.S_ISREG(binary.stat().st_mode):
        raise UnsupportedExecution('Invalid Codex runtime declaration')
    rules = {':minimal': 'read', str(binary): 'read', str(work): 'read'}
    for path in plan.write_slots:
        rules[str(path)] = 'write'
    for path in (*plan.protected, *plan.live_readonly):
        # A read-only descriptor still permits flock on the metadata writer's lock.
        rules[str(views._exact(path))] = 'deny' if path.suffix == '.lock' else 'read'
    for source in targets:
        rules[str(source)] = 'read'
    if any(entry.kind == 'author_task' for entry in plan.inputs):
        rules[str(work / 'science-task.json')] = 'deny'
    for name in ('.git', '.codex', '.pi', '.aws'):
        rules[str(work / name)] = 'deny'
    if not skills:
        rules[str(work / '.agents')] = 'deny'
    if any(any(char in key for char in '*?[]') for key in rules):
        raise UnsupportedExecution('Permission paths must be literal')
    table = _toml(dict(sorted(rules.items())))
    return ['-c', f'permissions.{PROFILE}.filesystem={table}',
            '-c', f'permissions.{PROFILE}.network.enabled={json.dumps(network)}',
            '-c', 'default_permissions='+json.dumps(PROFILE)]


def _npm_runtime(executable, search_path):
    # npm links bin/codex to @openai/codex/bin/codex.js. Grant that package,
    # the interpreter and the matching native companion, never node_modules.
    if executable.parts[-4:] != ('@openai', 'codex', 'bin', 'codex.js'):
        return ()
    package = executable.parents[1]
    node = shutil.which('node', path=search_path)
    if not node:
        raise UnsupportedExecution('The npm Codex launcher requires Node.js')
    runtime = [Path(node).resolve(strict=True), package]
    arch = {'arm64': 'arm64', 'x86_64': 'x64'}.get(os.uname().machine)
    if arch:
        native = package.parent / ('codex-darwin-' + arch)
        if native.is_dir() and not native.is_symlink():
            runtime.append(views._exact(native))
    return runtime


def prepare(sources, *, code_mounts, options, executable, context=None, skills=(), home=None, npm_runtime=()):
    """Preflight the task scope before any native submission."""
    binding = sources['job'].get('skill_binding') or {}
    expected = [(name, Path(binding['root']) / name / 'SKILL.md') for name in binding.get('items', ())]
    if [(row['name'], Path(row['path'])) for row in skills] != expected:
        raise UnsupportedExecution('Codex skills differ from the assigned task')
    if options['workspace'] == 'read-only' and options['network']:
        raise UnsupportedExecution('Unsupported read-only Codex network policy')
    # :minimal alone omits dependencies of Apple tools such as shasum.
    # Use the actual developer tools directly, avoiding xcode-select stubs.
    clt = experiment_client.COMMAND_LINE_TOOLS
    brew = experiment_client.HOMEBREW_PREFIX
    directories = (clt, brew / 'bin', brew / 'opt', brew / 'Cellar',
                   Path('/bin'), Path('/sbin'), Path('/usr/bin'), Path('/usr/sbin'),
                   Path('/usr/lib'), Path('/usr/libexec'), Path('/usr/share'), Path('/System/Library/Perl'))
    runtime = {path for path in directories if path.is_dir() and path.resolve() == path}
    # A system-wide prefix is not a dedicated interpreter installation.
    venv = experiment_client.venv_root()
    base = experiment_client.MAC_PYTHON
    for python in (base, venv):
        if python not in (None, Path('/usr'), Path('/usr/local'), Path('/opt'), brew):
            runtime.add(python)
    # An individual grant for uv's minor-version symlink can collapse to
    # its target. Use the Local runtime's read-only uv store for this layout.
    if venv is not None and base.parent.name == 'python' and base.name.startswith('cpython-'):
        from . import mac_command
        _, links = mac_command._launcher_files(venv / 'bin/python')
        if any(p.parent == base.parent and p.is_symlink() and p.resolve() == base for p in links):
            runtime.update(mac_command.python_environment([base]))
    if sources['native'].get('experiment_launcher') is not None:
        runtime.update(views.experiment_import_roots())
    root = collision_key(sources['root'])
    store = (sources.get('policy') or {}).get('codex_store') or {}
    profiles = {collision_key(p) for p in (home, store.get('home'), store.get('login')) if p}
    for path in runtime:
        key = collision_key(path)
        if path in (Path('/'), Path.home()) or root.is_relative_to(key) or key.is_relative_to(root):
            raise UnsupportedExecution('The Codex runtime overlaps the private instance')
        if any(profile.is_relative_to(key) or key.is_relative_to(profile) for profile in profiles):
            raise UnsupportedExecution('The Codex runtime overlaps a private profile')
    for path in npm_runtime:
        if (path in (Path('/'), Path.home()) or sources['root'].is_relative_to(path)
                or path.is_relative_to(sources['root'])):
            raise UnsupportedExecution('The npm Codex runtime overlaps the private instance')
        runtime.add(path)
    extra = (*sorted(runtime), *(Path(row['path']).parent for row in skills))
    with mac_input_view.task_view(sources, code_mounts=code_mounts, options=options,
                                  runtime_targets=(*extra, executable), codex_home=home,
                                  context=context) as (plan, targets):
        flags = permission_flags(sources['work'], (*targets, *extra), plan, executable=executable,
                                 network=options['network'], skills=skills)
        scratch = sources['work'] / 'work'
        if scratch in plan.write_slots:
            flags.extend(['-c', 'shell_environment_policy.set.TMPDIR='+_toml(str(scratch))])
        # g++ still uses xcrun. Direct clang needs the SDK normally selected by the shim.
        if clt in runtime:
            flags.extend(['-c', 'shell_environment_policy.set.DEVELOPER_DIR='+_toml(str(clt))])
            sdk = clt / 'SDKs/MacOSX.sdk'
            if sdk.is_dir() and sdk.resolve().is_relative_to(clt):
                flags.extend(['-c', 'shell_environment_policy.set.SDKROOT='+_toml(str(sdk))])
        return flags


def profile_command(args, flags, executable):
    """Replace the generated exec sandbox declaration before RPC translation."""
    from . import native_app_server
    original = native_app_server.invocation(args)
    if original['sandbox'] not in ('workspace-write', 'read-only') or not original['ignore_user_config']:
        raise UnsupportedExecution('A framework-owned Codex declaration is required')
    if 'scid_experiment' in original['config'].get('mcp_servers', {}):
        raise UnsupportedExecution('Managed experiment tools require a separate execution boundary')
    result = [str(executable), 'exec', *flags, '-c', 'notify=[]']
    # Roles without an experiment launcher use the same host tools.
    if 'shell_environment_policy' not in original['config']:
        result.extend(['-c', 'shell_environment_policy.set.PATH='+_toml(experiment_client.child_path(None))])
    index = 2
    while index < len(args):
        flag = args[index]
        if flag == '--sandbox' or (flag == '-c' and args[index+1].partition('=')[0] == 'sandbox_workspace_write'):
            index += 2
            continue
        result.append(flag)
        if flag in ('-c', '--model', '-C', '--output-schema', '--output-last-message'):
            index += 1
            result.append(args[index])
        index += 1
    return result, native_app_server.invocation(result)['command']


def _check_home(home, *, overrides=None):
    """Accept only understood preference groups. Never relay user values into argv."""
    from .native_app_server import tomllib
    config = views._exact(Path(home) / 'config.toml')
    if not os.path.lexists(config):
        return
    if not config.is_file() or config.stat().st_size > 1024 * 1024:
        raise UnsupportedExecution('Invalid Codex config.toml')
    try:
        with config.open('rb') as stream:
            settings = tomllib.load(stream)
    except (ValueError, RecursionError):
        raise UnsupportedExecution('Invalid Codex config.toml') from None
    supported = {'model', 'model_reasoning_effort', 'approval_policy', 'sandbox_mode', 'sandbox_workspace_write', 'notify',
                 'mcp_servers', 'plugins', 'marketplaces', 'projects', 'service_tier', 'tui', 'notice',
                 'features', 'desktop'}
    features = settings.get('features', {})
    desktop = settings.get('desktop', {})
    # The app-server transport has no exec --ignore-user-config switch.
    if overrides is not None:
        for key in ('model_reasoning_effort', 'service_tier'):
            if key in settings and key not in overrides:
                raise UnsupportedExecution(f'Codex config.toml would set undeclared {key}')
    if (settings.keys() - supported or not isinstance(features, dict)
            or settings.get('sandbox_mode') not in (None, 'workspace-write', 'read-only')
            or features.keys() - {'apps', 'plugins', 'multi_agent', 'fast_mode'}
            or not isinstance(desktop, dict)
            or any(key != 'conversationDetailMode' or not isinstance(value, str)
                   for key, value in desktop.items())):
        raise UnsupportedExecution('Unsupported inherited settings in Codex config.toml')


def _disable_services(config):
    """Codex merges tables. Disable each service by its literal CLI key."""
    servers = config.get('mcp_servers')
    if not isinstance(servers, dict):
        raise UnsupportedExecution('Codex service inventory unavailable')
    flags = []
    for name, server in sorted(servers.items()):
        if not isinstance(server, dict) or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise UnsupportedExecution('Unsupported Codex service declaration')
        if server.get('enabled') is not False:
            flags.extend(['-c', f'mcp_servers.{name}.enabled=false'])
    return flags


def _selected_skills(sources, home, context):
    from . import skill_supply
    if not sources['job'].get('skill_binding'):
        return ()
    root = sources['root']
    skills = skill_supply.load_selected_resources(root, sources['policy'], sources['job'])['resources']
    # The projection owner already checked each entry in .agents/skills.
    # A parent deny also blocks traversal to the selected symlinks.
    if skills and any(child.name != 'skills' for child in (sources['work'] / '.agents').iterdir()):
        raise UnsupportedExecution('Unexpected sibling in the Codex skill projection')
    inventory = views._Inventory(context)
    inventory.reject_links = inventory.observe_links = True
    for row in skills:
        bundle = views._exact(Path(row['path']).parent)
        if any(bundle.is_relative_to(p) or p.is_relative_to(bundle) for p in (root, home)):
            raise UnsupportedExecution('Selected skill overlaps the instance or Codex home')
        for path, _ in inventory.walk(bundle):
            if inventory.link_facts[path] > 1:
                raise UnsupportedExecution('Selected skill has an unqualified hard link')
    return skills


def _check_capacity(command, env):
    """Reject a known exec overflow before spawning, without logging private arguments."""
    limit = os.sysconf('SC_ARG_MAX')
    size = sum(len(os.fsencode(arg)) + 1 for arg in command)
    size += sum(len(os.fsencode(k)) + len(os.fsencode(v)) + 2 for k, v in env.items())
    # Reserve the path/auxiliary page and the argv/envp pointer tables.
    size += os.sysconf('SC_PAGESIZE') + (len(command) + len(env) + 2) * struct.calcsize('P')
    if 0 < limit < size:
        raise UnsupportedExecution('Codex arguments and environment exceed the operating system launch limit')


def _probe(operation, request, *args, **kwargs):
    """Only the inventory RPCs prove non-submission, even if their cleanup fails."""
    try:
        return request(*args, **kwargs)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise MetadataPreflightError(error, operation) from error


def _check_skills(command, work, env, skills, timeout):
    from . import budget_notice
    _check_capacity(command, env)
    result = _probe('skills/list', budget_notice._metadata_request, command, work, env, method='skills/list',
        params=dict(cwds=[str(work)], forceReload=True), timeout=timeout)
    data = result.get('data') if isinstance(result, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise UnsupportedExecution('Codex skill inventory unavailable')
    row = data[0]
    if row.get('cwd') != str(work) or row.get('errors') != [] or not isinstance(row.get('skills'), list):
        raise UnsupportedExecution('Codex skill inventory unavailable')
    expected = {item['name']: item['path'] for item in skills}
    pending = set(expected)
    for item in row['skills']:
        if not isinstance(item, dict) or type(item.get('enabled')) is not bool:
            raise UnsupportedExecution('Codex skill inventory unavailable')
        if not item['enabled']:
            continue
        name = item.get('name')
        if not isinstance(name, str) or not isinstance(item.get('path'), str):
            raise UnsupportedExecution('Codex skill inventory unavailable')
        if item.get('scope') == 'system' and name not in expected:
            continue
        if item.get('scope') != 'repo' or name not in pending or expected[name] != item['path']:
            raise UnsupportedExecution('Codex did not discover the exact selected skills')
        pending.remove(name)
    if pending:
        raise UnsupportedExecution('Codex did not discover the exact selected skills')


def launch_facts(backend, sources, *, home, args, code_mounts, context):
    """Qualify inherited settings and resolve the actual executable."""
    from . import native_app_server
    from .backends import _native_options
    legacy = backend.options is None
    options = _native_options(None) if legacy else backend.options
    if legacy:
        # Retained exec sessions do not have a frozen app-server transport.
        args = [*args[:2], '--ignore-user-config', '-c', 'web_search="disabled"',
                '-c', 'features.apps=false', '-c', 'features.plugins=false', *args[2:]]
    declaration = native_app_server.invocation(args)
    if (not declaration['ignore_user_config'] or declaration['cwd'] != str(sources['work'])
            or declaration['sandbox'] != options['workspace']):
        raise UnsupportedExecution('Codex invocation differs from the assigned workspace')
    _check_home(home, overrides=None if legacy else declaration['config'])
    program = shutil.which(backend.launcher[0])
    if not program:
        raise UnsupportedExecution('The selected Codex executable is unavailable')
    # Keep the selected codex entry point for exec and all RPC processes.
    # An npm link can resolve to codex.js. Only the read grant needs that target.
    binary = Path(program).absolute()
    skills = _selected_skills(sources, Path(home), context)
    executable = binary.resolve(strict=True)
    search_path = str(binary.parent) + os.pathsep + os.environ.get('PATH', os.defpath)
    flags = prepare(sources, skills=skills, code_mounts=code_mounts, options=options,
                    executable=executable, context=context, home=home,
                    npm_runtime=_npm_runtime(executable, search_path))
    if legacy:
        try:
            from . import budget_notice, turn_input
            command, inventory = profile_command(args, flags, binary)
            # Retained exec has no hook preflight. Inspect the same CLI and
            # workspace before returning an executable command, even with no
            # requested skills. This RPC starts neither a thread nor a turn.
            env = dict(os.environ)
            backend.apply_home(env, home, isolated=True)
            env['PATH'] = search_path
            env.pop(turn_input.ENV, None)
            _check_capacity(inventory, env)
            config = _probe('config/read', budget_notice.read_config, inventory, sources['work'], env,
                            timeout=min(15, context.remaining_seconds()))
            disabled = _disable_services(config)
            if disabled:
                command, inventory = profile_command(args, [*flags, *disabled], binary)
            _check_capacity(command, env)
            _check_skills(inventory, sources['work'], env, skills, min(15, context.remaining_seconds()))
            return dict(enforcement='mac_codex_exec', release_view=mac_input_view.retire,
                        command=command)
        except BaseException as error:
            if not isinstance(error, MetadataPreflightError) or error.session_cleanup_pid is None:
                mac_input_view.retire(sources['root'], sources['work'])
            raise
    return dict(enforcement='mac_codex_profile', release_view=mac_input_view.retire,
                binary=binary, flags=flags, home=Path(home), skills=skills)


def report_preflight(diagnostic, error):
    """Keep the native diagnostic format without copying argv or server output."""
    if diagnostic is None:
        return
    code = error.code if isinstance(error, MetadataPreflightError) else type(error).__name__
    message = f'{code}: {_preflight_reason(error)}'.encode('utf-8', errors='replace')[:1024]
    diagnostic(b'Budget notice preflight: ' + message + b'\n')


def launch(backend, args, work, attempt, env, facts, context, *, diagnostic=None):
    """Require the verified hook transport. Never fall through to bare exec."""
    from . import budget_notice, turn_input
    from .backends import _verify_budget_helper
    from . import native_app_server
    _check_home(facts['home'], overrides=native_app_server.invocation(args)['config'])
    binary = facts['binary']
    env['PATH'] = str(binary.parent) + os.pathsep + env.get('PATH', os.defpath)
    env['CODEX_HOME'] = str(facts['home'])
    env.pop(turn_input.ENV, None)
    _verify_budget_helper(work)
    scoped, probe = profile_command(args, facts['flags'], binary)
    # The probe never starts a thread. The final server independently checks
    # its own configuration before either thread/start or thread/resume.
    _check_capacity(probe, env)
    config = _probe('config/read', budget_notice.read_config, probe, work, env,
                    timeout=min(15, context.remaining_seconds()))
    scoped[2:2] = _disable_services(config)
    hooks = budget_notice.definition(work, attempt)
    candidate = backend.budget_hook_args(scoped, hooks)
    inventory = backend.hook_inventory_args(candidate, work)
    inventory[0] = str(binary)
    _check_skills(inventory, work, env, facts['skills'], min(15, context.remaining_seconds()))
    observed = _probe('hooks/list', budget_notice.list_hooks, inventory, work, env,
                      timeout=min(15, context.remaining_seconds()))
    before = None
    observed_hooks = budget_notice.inventory(observed, work)
    if any(hook['enabled'] and hook['isManaged'] and hook['trustStatus'] == 'managed'
           for hook in observed_hooks.values()):
        # System policy survives --ignore-user-config. Only admit hooks which
        # also exist unchanged without this attempt's metadata definitions.
        baseline = backend.hook_inventory_args(scoped, work)
        baseline[0] = str(binary)
        before = _probe('hooks/list', budget_notice.list_hooks, baseline, work, env,
                        timeout=min(15, context.remaining_seconds()))
    budget_notice.validate_hook_trust(before, observed, hooks, work, owned_config=True)
    if observed['data'][0]['warnings']:
        report_preflight(diagnostic, ValueError('Native hook warnings present; exact required definitions and trust qualified'))
    context.remaining_seconds()
    command = backend.transport_args(backend.budget_hook_args(scoped, hooks, trusted=True))
    if before is not None:
        command[2:2] = ['--qualified-hooks', native_app_server.hook_inventory_digest(observed_hooks)]
    queue = getattr(backend, '_turn_input', None)
    if queue is not None:
        env[turn_input.ENV] = str(queue['inbox'])
    _check_capacity(command, env)
    return command, dict(status='available', mechanism='codex_post_tool_use')
