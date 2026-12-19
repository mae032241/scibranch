"""No real credentials or network. Kernel enforcement is a separate acceptance check."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import mac_pi_sandbox as seatbelt


@pytest.fixture
def policy(tmp_path):
    work = tmp_path/'work "quote" (allow default)'
    agent = tmp_path/'agent'
    scratch = tmp_path/'scratch'
    for folder in (work, agent, scratch, work/'output', agent/'bin'):
        folder.mkdir()
    runtime = seatbelt.Runtime(tmp_path/'pi/bin/pi', tmp_path/'node/bin/node', tmp_path/'pi',
        (tmp_path/'node/lib/libnode.dylib',), (agent/'bin/fd', agent/'bin/rg'))
    return dict(runtime=runtime, agent=agent, scratch=scratch, read=[work], write=[work/'output'],
                protected=[work/'output/absent'], network=False)


def test_parameterized_paths_and_reserved_controls(policy):
    args = seatbelt.prefix(**policy)
    assert args[0] == '/usr/bin/sandbox-exec'
    assert args[-2] == '-p'
    source = args[-1]
    assert '(deny default)' in source and '(allow default)' not in source
    assert '(import "dyld-support.sb")' in source
    assert '(allow network*)' not in source
    keys = {Path(arg.split('=', 1)[1]):arg[2:].split('=', 1)[0] for arg in args[1:-2]}
    def has(rule, path):
        return any(line.startswith('(' + rule + ' ') and f'(param "{keys[path]}")' in line
                   for line in source.splitlines())
    agent = policy['agent']
    assert has('allow file-read-metadata', agent)
    assert not has('allow file-read*', agent)
    assert has('allow file-read*', agent/'auth.json')
    assert not has('allow file-read* file-write*', agent/'auth.json')
    assert has('allow file-read* file-write*', agent/'auth.json.lock')
    assert has('deny file-write*', policy['protected'][0])
    assert has('deny file-write-unlink', policy['write'][0])
    assert '(allow network*)' in seatbelt.prefix(**dict(policy, network=True))[-1]


def test_login_and_inbox_are_not_copied_to_environment(policy, monkeypatch):
    for key in ('OPENAI_API_KEY', 'SCID_TURN_INPUT', 'NODE_OPTIONS', 'SSH_AUTH_SOCK', 'BASH_ENV'):
        monkeypatch.setenv(key, 'sentinel')
    env = policy['runtime'].environment(agent=policy['agent'], scratch=policy['scratch'])
    assert env['PI_CODING_AGENT_DIR'] == str(policy['agent'])
    assert env['HOME'] == env['TMPDIR'] == str(policy['scratch'])
    assert 'sentinel' not in repr(env)


@pytest.mark.parametrize('entry', ['auth.json', 'settings.json', 'models.json', 'auth.json.lock'])
def test_login_aliases_fail_before_launch(policy, entry):
    (policy['agent']/entry).symlink_to(policy['scratch'])
    with pytest.raises(ValueError):
        seatbelt.prefix(**policy)


@pytest.mark.parametrize('key', ['read', 'write'])
def test_agent_directory_is_never_an_input_or_write_slot(policy, key):
    policy[key].append(policy['agent'])
    with pytest.raises(ValueError, match='overlaps'):
        seatbelt.prefix(**policy)


def test_homebrew_link_grants_follow_loaded_libraries_only(tmp_path, policy):
    from dataclasses import replace
    opt = tmp_path/'opt'
    opt.mkdir()
    keg = tmp_path/'Cellar/example/1.0'
    lib = keg/'lib'
    lib.mkdir(parents=True)
    loaded = lib/'example.1.0.dylib'
    loaded.touch()
    other = lib/'other.1.0.dylib'
    other.touch()
    (lib/'example.1.dylib').symlink_to(loaded.name)
    (lib/'other.dylib').symlink_to(other.name)
    (opt/'example').symlink_to(keg)
    (opt/'unrelated').symlink_to(policy['agent'])
    aliases = seatbelt._library_aliases({loaded}, opt)
    assert set(aliases) == {opt/'example', lib/'example.1.dylib'}
    policy['runtime'] = replace(policy['runtime'], libraries=(loaded,), aliases=aliases)
    args = seatbelt.prefix(**policy)
    for path in aliases:
        name, = [arg[2:].split('=', 1)[0] for arg in args[1:-2] if arg.endswith('=' + str(path))]
        assert f'(literal (param "{name}"))' in args[-1]
        assert f'(subpath (param "{name}"))' not in args[-1]
