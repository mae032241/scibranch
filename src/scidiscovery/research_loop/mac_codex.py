"""Compile one native input view to a process-local Codex permission profile."""
import json
import os
from pathlib import Path
import re
import shutil
import stat

from . import mac_input_view, shared_input_views as views
from .experiments import UnsupportedExecution
from .native_app_server import NATIVE_PROFILE as PROFILE


def _check_writes(plan, context):
    """A writable hard link may alias a protected original outside the task."""
    inventory = views._Inventory(context)
    inventory.observe_links = True
    for slot in plan.write_slots:
        views._identity(slot)
        for path, _ in inventory.walk(slot):
            if inventory.link_facts[path] > 1 and path not in plan.protected and not any(
                    path.is_relative_to(root) for root in plan.live_readonly):
                raise UnsupportedExecution('A writable slot contains an unqualified hard link')


def permission_flags(work, entries, plan, *, executable, network, context=None):
    """Serialize exact grants only. No user configuration or shell interpolation."""
    work = views._exact(work)
    binary = views._exact(executable)
    if type(network) is not bool or not stat.S_ISREG(binary.stat().st_mode):
        raise UnsupportedExecution('Invalid Codex runtime declaration')
    if any(path == work or not path.is_relative_to(work) or '..' in path.parts
           for path in (*plan.write_slots, *plan.live_readonly, *plan.protected)):
        raise UnsupportedExecution('Workspace rule is outside the assigned node')
    _check_writes(plan, context)
    rules = {':minimal': 'read', str(binary): 'read', str(work): 'read'}
    for path in plan.write_slots:
        rules[str(path)] = 'write'
    for path in (*plan.protected, *plan.live_readonly):
        rules[str(views._exact(path))] = 'read'
    for entry in entries:
        source = views._exact(entry.source)
        if not entry.destination.is_relative_to(work / 'inputs') or not entry.destination.samefile(source):
            raise UnsupportedExecution('Unverified input view entry')
        if not source.is_relative_to(work):
            if work.is_relative_to(source):
                raise UnsupportedExecution('A read grant would expose the instance')
            rules[str(source)] = 'read'
    for name in ('.git', '.agents', '.codex', '.pi', '.aws'):
        rules[str(work / name)] = 'deny'
    if any(any(char in key for char in '*?[]') for key in rules):
        raise UnsupportedExecution('Permission paths must be literal')
    table = ','.join(json.dumps(key, ensure_ascii=False)+'='+json.dumps(value)
                     for key, value in sorted(rules.items()))
    return ['-c', f'permissions.{PROFILE}.filesystem={{{table}}}',
            '-c', f'permissions.{PROFILE}.network.enabled={json.dumps(network)}',
            '-c', 'default_permissions='+json.dumps(PROFILE)]


def prepare(sources, *, code_mounts, options, executable, context=None):
    """Preflight the initial external Worker scope before any native submission."""
    from dataclasses import replace
    from . import access_plan, budget_notice
    job, work = sources['job'], sources['work']
    if (options['workspace'] == 'read-only' and options['network']
            or job.get('role') != 'W' or job.get('formal_review') or job.get('experiment_mode') != 'external'
            or (job.get('skill_binding') or {}).get('items') or sources['wake'] or sources['author'] is not None
            or options.get('subagents') or options.get('web') != 'disabled'
            or options.get('sandbox_workspace_write', {}).get('writable_roots')):
        raise UnsupportedExecution('Unsupported native macOS Codex task or permissions')
    plan = access_plan.preview(sources, code_mounts=code_mounts, workspace=options['workspace'])
    attempt = sources['native']['intent'].get('attempt', 0)
    protected = (*plan.protected, work / 'work/.turn-input',
                 *(budget_notice.metadata_path(work, number) for number in range(attempt + 1)))
    plan = replace(plan, protected=protected)
    binding = views._load_dynamic_binding(sources['root'], work)
    for slot in plan.write_slots:
        views._exact(slot).mkdir(mode=0o700, exist_ok=True)
    entries = mac_input_view.prepare(sources, plan, context=context)
    try:
        flags = permission_flags(work, entries, plan, executable=executable,
                                 network=options['network'], context=context)
        views._observe_dynamic_binding(sources['root'], work, binding)
        return flags
    except BaseException:
        mac_input_view.retire(sources['root'], work)
        raise


def profile_command(args, flags, executable):
    """Replace the generated exec sandbox declaration before RPC translation."""
    from . import native_app_server
    original = native_app_server.invocation(args)
    if original['sandbox'] not in ('workspace-write', 'read-only') or not original['ignore_user_config']:
        raise UnsupportedExecution('A framework-owned Codex declaration is required')
    if 'scid_experiment' in original['config'].get('mcp_servers', {}):
        raise UnsupportedExecution('Managed experiment tools require a separate execution boundary')
    result = [str(executable), 'exec', *flags, '-c', 'notify=[]']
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
    native_app_server.invocation(result)
    return result


def _check_home(home):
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
    supported = {'model', 'approval_policy', 'sandbox_mode', 'sandbox_workspace_write', 'notify',
                 'mcp_servers', 'plugins', 'marketplaces', 'projects', 'service_tier', 'tui', 'notice',
                 'features'}
    features = settings.get('features', {})
    if (settings.keys() - supported or not isinstance(features, dict)
            or features.keys() - {'apps', 'plugins', 'multi_agent', 'fast_mode'}):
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


def launch_facts(backend, sources, *, home, args, code_mounts, context):
    """Qualify inherited settings and resolve the actual executable."""
    from . import native_app_server
    declaration = native_app_server.invocation(args)
    if (not declaration['ignore_user_config'] or declaration['cwd'] != str(sources['work'])
            or declaration['sandbox'] != backend.options['workspace']):
        raise UnsupportedExecution('Codex invocation differs from the assigned workspace')
    _check_home(home)
    program = shutil.which(backend.launcher[0])
    if not program:
        raise UnsupportedExecution('The selected Codex executable is unavailable')
    binary = Path(program).resolve(strict=True)
    flags = prepare(sources, code_mounts=code_mounts, options=backend.options,
                    executable=binary, context=context)
    return dict(enforcement='mac_codex_profile', release_view=mac_input_view.retire,
                binary=binary, flags=flags, home=Path(home))


def launch(backend, args, work, attempt, env, facts, context):
    """Require the verified hook transport. Never fall through to bare exec."""
    from . import budget_notice, native_app_server, turn_input
    from .backends import _verify_budget_helper
    _check_home(facts['home'])
    binary = facts['binary']
    env['PATH'] = str(binary.parent) + os.pathsep + env.get('PATH', os.defpath)
    env['CODEX_HOME'] = str(facts['home'])
    env.pop(turn_input.ENV, None)
    _verify_budget_helper(work)
    scoped = profile_command(args, facts['flags'], binary)
    # The probe never starts a thread. The final server independently checks
    # its own configuration before either thread/start or thread/resume.
    probe = native_app_server.invocation(scoped)['command']
    config = budget_notice.read_config(probe, work, env, timeout=min(15, context.remaining_seconds()))
    scoped[2:2] = _disable_services(config)
    hooks = budget_notice.definition(work, attempt)
    candidate = backend.budget_hook_args(scoped, hooks)
    inventory = backend.hook_inventory_args(candidate, work)
    inventory[0] = str(binary)
    observed = budget_notice.list_hooks(inventory, work, env, timeout=min(15, context.remaining_seconds()))
    budget_notice.validate_hook_trust(None, observed, hooks, work, owned_config=True)
    context.remaining_seconds()
    command = backend.transport_args(backend.budget_hook_args(scoped, hooks, trusted=True))
    queue = getattr(backend, '_turn_input', None)
    if queue is not None:
        env[turn_input.ENV] = str(queue['inbox'])
    return command, dict(status='available', mechanism='codex_post_tool_use')
