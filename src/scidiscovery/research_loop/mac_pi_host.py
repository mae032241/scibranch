"""Trusted macOS Pi tasks use managed workspace paths with host permissions."""
import os
from pathlib import Path
import shutil
import subprocess

from . import pi_namespace as namespace


def environment():
    """Keep controller variables and the private turn inbox out of the Pi environment."""
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'TMPDIR') if key in os.environ}
    agent = namespace.agent_directory()
    env['PATH'] = os.pathsep.join((env.get('PATH', os.defpath), str(agent/'bin')))
    env.update(PI_CODING_AGENT_DIR=str(agent), PI_OFFLINE='1', PI_SKIP_VERSION_CHECK='1')
    return env


def launch(child, **options):
    return subprocess.Popen(child, env=environment(), **options)


def load_facts(root, job, work, *, policy, native_home, native_argv, context, selected_code,
               source_facts, observation=None, tools_extension=None):
    """Qualify closed Pi resources before publishing registered task inputs."""
    import sys
    from . import mac_input_view, pi_backend, pi_observation, pi_tools, pi_transport, shared_input_views
    from .backends import _verify_budget_helper, role_settings
    from .pi_sessions import session_path

    options = pi_backend.validate_configuration(policy.get('native_options'))
    pi_backend.validate_launcher(native_argv)
    if (policy.get('project') != job.get('project') or source_facts is None or selected_code is None
            or source_facts['root'] != root or source_facts['work'] != work or source_facts['job'] != job
            or policy.get('native_launcher_argv') != list(native_argv)
            or role_settings(source_facts['policy'], job=job) != policy or observation is None):
        raise namespace._unsupported('requires the owner-bound task and observer')
    home = namespace._ordinary(native_home, directory=True)
    agent = namespace._ordinary(namespace.agent_directory(), directory=True)
    namespace._ordinary(home/'sessions', directory=True)
    storage = Path(policy.get('pi_session_root', root/'native-homes'))
    if (not home.is_relative_to(storage) or namespace.overlaps(agent, root)
            or namespace.overlaps(agent, storage) or namespace.overlaps(work, home)):
        raise namespace._unsupported('Pi runtime, login or session roots overlap')
    resource_policy = pi_transport.load_resource_settings(agent, work, mode=options.get('resource_mode', 'closed'))
    proof = pi_transport.observation_proof(observation)
    if proof['workspace'] != str(work) or proof['path'] != str(session_path(home, work)):
        raise namespace._unsupported('Pi observer belongs to another session')
    helper = _verify_budget_helper(work)
    observer = namespace._ordinary(proof['extension'], directory=False)
    if observer.read_bytes() != pi_observation.extension_source(work, proof).encode():
        raise namespace._unsupported('Pi observer source changed')
    tools = ()
    if tools_extension is not None:
        if str(tools_extension) != pi_tools.extension_path(str(observer)):
            raise namespace._unsupported('Pi tool source belongs to another observer')
        tool = namespace._ordinary(tools_extension, directory=False)
        if tool.read_bytes() != pi_tools.extension_source().encode():
            raise namespace._unsupported('Pi tool source changed')
        tools = (tool,)
    entry = shutil.which(native_argv[0])
    if entry is None:
        raise namespace._unsupported('selected launcher unavailable')
    launcher = namespace._ordinary(Path(entry).resolve(strict=True), directory=False)
    resources, bundles = namespace.selected_resources(root, job, work, policy, agent, home)
    if job.get('project') is not None:
        namespace.project_boundary(job['project'], root=root, work=work,
            protected=[home, agent, launcher, Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), *bundles])
    inventory = shared_input_views._Inventory(context)
    inventory.reject_links = inventory.observe_links = True
    for bundle in bundles:
        for path, _ in inventory.walk(bundle):
            if inventory.link_facts[path] > 1:
                raise namespace._unsupported('selected Skill has an unqualified hard link')
    sources = {str(path): path for path in (helper, *bundles)}
    with mac_input_view.task_view(source_facts, code_mounts=selected_code, options=options, context=context):
        return dict(enforcement='mac_pi_host', release_view=mac_input_view.retire,
            launcher=launcher, launcher_argument=native_argv[0], work=work,
            rpc_prefix=(sys.executable, '-m', 'scidiscovery.research_loop.pi_transport'),
            readonly=options['workspace'] == 'read-only', resource_policy=resource_policy, resources=resources['resources'],
            observer_sources=(observer,), tools_sources=tools, readonly_sources=sources)
