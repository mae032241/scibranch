"""Compile one native input view to a process-local Codex permission profile."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

from . import mac_input_view, shared_input_views as views
from .experiments import UnsupportedExecution
from .native_app_server import NATIVE_PROFILE as PROFILE


def permission_flags(work, targets, plan, *, executable, network):
    """Serialize exact grants only. No user configuration or shell interpolation."""
    work = views._exact(work)
    binary = views._exact(executable)
    if type(network) is not bool or not stat.S_ISREG(binary.stat().st_mode):
        raise UnsupportedExecution('Invalid Codex runtime declaration')
    rules = {':minimal': 'read', str(binary): 'read', str(work): 'read'}
    for path in plan.write_slots:
        rules[str(path)] = 'write'
    for path in (*plan.protected, *plan.live_readonly):
        rules[str(views._exact(path))] = 'read'
    for source in targets:
        rules[str(source)] = 'read'
    if any(entry.kind == 'author_task' for entry in plan.inputs):
        rules[str(work / 'science-task.json')] = 'deny'
    for name in ('.git', '.agents', '.codex', '.pi', '.aws'):
        rules[str(work / name)] = 'deny'
    if any(any(char in key for char in '*?[]') for key in rules):
        raise UnsupportedExecution('Permission paths must be literal')
    table = ','.join(json.dumps(key, ensure_ascii=False)+'='+json.dumps(value)
                     for key, value in sorted(rules.items()))
    return ['-c', f'permissions.{PROFILE}.filesystem={{{table}}}',
            '-c', f'permissions.{PROFILE}.network.enabled={json.dumps(network)}',
            '-c', 'default_permissions='+json.dumps(PROFILE)]


def _additional_writes(plan, sources, targets, options, context):
    roots = options.get('sandbox_workspace_write', {}).get('writable_roots', [])
    if not roots:
        return plan
    job = sources['job']
    if options['workspace'] != 'workspace-write' or job.get('formal_review') or sources.get('author'):
        raise UnsupportedExecution('Additional writable roots conflict with restricted task scope')
    protected = {sources['root'], Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(),
                 Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')).resolve(), *targets}
    if job.get('public_root'):
        protected.add(Path(job['public_root']))
    extra = tuple(dict.fromkeys(views._exact(path) for path in roots))
    for path in extra:
        if (not path.is_dir() or any(p.is_relative_to(path) or path.is_relative_to(p)
                for p in protected) or Path.home().is_relative_to(path)):
            raise UnsupportedExecution('Additional writable directory overlaps a protected location')
    mac_input_view._check_writes(replace(plan, write_slots=extra), context)
    return replace(plan, write_slots=(*plan.write_slots, *extra))


def prepare(sources, *, code_mounts, options, executable, context=None, skills=()):
    """Preflight the task scope before any native submission."""
    binding = sources['job'].get('skill_binding') or {}
    expected = [(name, Path(binding['root']) / name / 'SKILL.md') for name in binding.get('items', ())]
    if [(row['name'], Path(row['path'])) for row in skills] != expected:
        raise UnsupportedExecution('Codex skills differ from the assigned task')
    if options['workspace'] == 'read-only' and options['network']:
        raise UnsupportedExecution('Unsupported read-only Codex network policy')
    with mac_input_view.task_view(sources, code_mounts=code_mounts, options=options,
                                  context=context) as (plan, targets):
        if sources['native'].get('experiment_launcher') is not None:
            # The thin exp client needs the interpreter and installed package.
            # The Docker CLI and its socket remain with the host bridge.
            runtime = {Path(sys.base_prefix).resolve(), *views.experiment_import_roots()}
            if any(p in (Path('/'), Path.home()) or sources['root'].is_relative_to(p)
                   or p.is_relative_to(sources['root']) for p in runtime):
                raise UnsupportedExecution('The exp runtime overlaps the private instance')
            targets = (*targets, *sorted(runtime))
        targets = (*targets, *(Path(row['path']).parent for row in skills))
        plan = _additional_writes(plan, sources, targets, options, context)
        return permission_flags(sources['work'], targets, plan, executable=executable,
                                network=options['network'])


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


def _selected_skills(sources, home, context):
    from . import skill_supply
    if not sources['job'].get('skill_binding'):
        return ()
    root = sources['root']
    skills = skill_supply.load_selected_resources(root, sources['policy'], sources['job'])['resources']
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


def _check_skills(command, work, env, skills, timeout):
    from . import budget_notice
    result = budget_notice._metadata_request(command, work, env, method='skills/list',
        params=dict(cwds=[str(work)], forceReload=True), timeout=timeout)
    row, = result['data']
    expected = {item['name']: item['path'] for item in skills}
    observed = [(item['name'], item['path']) for item in row['skills'] if item['enabled']
                and (item['scope'] == 'repo' or item['name'] in expected)]
    if (row['cwd'] != str(work) or row['errors'] or len(observed) != len(expected)
            or dict(observed) != expected):
        raise UnsupportedExecution('Codex did not discover the exact selected skills')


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
    skills = _selected_skills(sources, Path(home), context)
    flags = prepare(sources, skills=skills, code_mounts=code_mounts, options=backend.options,
                    executable=binary, context=context)
    return dict(enforcement='mac_codex_profile', release_view=mac_input_view.retire,
                binary=binary, flags=flags, home=Path(home), skills=skills)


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
    if facts.get('skills'):
        _check_skills(inventory, work, env, facts['skills'], min(15, context.remaining_seconds()))
    observed = budget_notice.list_hooks(inventory, work, env, timeout=min(15, context.remaining_seconds()))
    budget_notice.validate_hook_trust(None, observed, hooks, work, owned_config=True)
    context.remaining_seconds()
    command = backend.transport_args(backend.budget_hook_args(scoped, hooks, trusted=True))
    queue = getattr(backend, '_turn_input', None)
    if queue is not None:
        env[turn_input.ENV] = str(queue['inbox'])
    return command, dict(status='available', mechanism='codex_post_tool_use')
