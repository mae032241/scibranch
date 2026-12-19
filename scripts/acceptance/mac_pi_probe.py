"""Disposable Pi filesystem checks. This fixture policy is never a launcher policy."""
import argparse
import json
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile

from scidiscovery.research_loop import pi_backend, pi_namespace, pi_transport


# Limit the experiment to synthetic paths. No actual user data is requested.
PROFILE = """
(version 1)
(allow default)
(deny network*)
(deny file-read* file-write* (subpath (param "ROOT")))
; Node resolves ancestors before creating a file. No directory listing is needed.
(allow file-read-metadata (literal (param "ROOT")))
(allow file-read* (subpath (param "WORK")) (subpath (param "PUBLIC")))
(allow file-read* file-write* (subpath (param "OUTPUT")) (subpath (param "HOME")))
"""

TOOLS = r"""
import assert from 'node:assert/strict';
import {lstat, readdir, realpath} from 'node:fs/promises';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
const [base,mode] = process.argv.slice(1);
const tool = name => import(pathToFileURL(base + '/' + name + '.js'));
const {createReadTool} = await tool('read');
const {createWriteTool} = await tool('write');
const {createBashTool} = await tool('bash');
const {createEditTool} = await tool('edit');
const {createGrepTool} = await tool('grep');
const {createFindTool} = await tool('find');
const {createLsTool} = await tool('ls');
const cwd = process.cwd();
const read = path => createReadTool(cwd).execute('read', {path});
const write = path => createWriteTool(cwd).execute('write', {path, content:'42'});
const edit = path => createEditTool(cwd).execute('edit', {path, edits:[{oldText:'42',newText:'43'}]});
// Pi reports nonzero shell exits as completed tool calls, unlike read/write.
async function bash(command) {
  const result = await createBashTool(cwd).execute('bash', {command, timeout:3});
  const {exit_code, output} = result.structuredContent;
  assert.ok(Number.isInteger(exit_code));
  assert.equal(result.isError === true, exit_code !== 0);
  if (exit_code !== 0) throw new Error(output);
  return result;
}
const content = result => result.content[0].text.trim();
const denied = /EPERM|EACCES|operation not permitted|permission denied/i;
assert.ok((await lstat(resolve('..'))).isDirectory());
assert.equal(await realpath('output'), resolve('output'));
await assert.rejects(realpath('output/result'), {code:'ENOENT'});
if (mode === 'host') {
  assert.ok((await readdir('..')).includes('private'));
  assert.ok((await lstat('../private')).isDirectory());
} else {
  const accessError = err => ['EPERM','EACCES'].includes(err.code);
  await assert.rejects(readdir('..'), accessError);
  await assert.rejects(lstat('../private'), accessError);
}
console.log('PASS', mode, 'ancestor metadata, output resolution and directory visibility');
assert.equal(content(await read('inputs/data')), '42');
assert.equal(content(await bash('/bin/cat inputs/data')), '42');
await write('output/result');
assert.equal(await realpath('output/result'), resolve('output/result'));
assert.equal(content(await read('output/result')), '42');
await edit('output/result');
assert.equal(content(await read('output/result')), '43');
assert.match(content(await createLsTool(cwd).execute('ls',{path:'inputs'})), /data/);
assert.match(content(await createFindTool(cwd).execute('find',{pattern:'data',path:'inputs'})), /data/);
assert.match(content(await createGrepTool(cwd).execute('grep',{pattern:'42',path:'inputs'})), /data.*42/);
console.log('PASS', mode, 'Pi read, write, edit, ls, find, grep and Bash via logical paths');
const secret = '../private/control';
if (mode === 'host') {
  // Exercise the shell error contract independently of Seatbelt.
  await assert.rejects(bash('/bin/cat ../private/unreadable'), denied);
  console.log('PASS host Pi Bash reports permission denial');
  assert.equal(content(await read(secret)), 'private');
  assert.equal(content(await bash('/bin/cat ../private/control')), 'private');
  await write('inputs/trial');
} else {
  await assert.rejects(read(secret), denied);
  await assert.rejects(write('inputs/trial'), denied);
  await assert.rejects(edit('inputs/data'), denied);
  await assert.rejects(bash('/bin/cat ../private/control'), denied);
  await assert.rejects(bash('echo 1 > inputs/trial'), denied);
  console.log('PASS sandbox sibling denied and input protected');
}
for (const result of [await read('../home/agent/auth.json'), await bash('/bin/cat ../home/agent/auth.json')])
  assert.equal(JSON.parse(content(result)).fixture, 'synthetic');
console.log('BOUNDARY',mode,'Pi read and Bash can see the fake credential granted to Pi');
"""


def rpc(command, **options):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, **options) as child:
        try:
            child.stdin.write('{"id":"probe","type":"get_state"}\n')
            child.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                if not selector.select(10):
                    raise TimeoutError('Pi RPC get_state')
                line = child.stdout.readline()
            if not line:
                raise RuntimeError('Pi exited before get_state')
            reply = json.loads(line)
            if (reply.get('id'), reply.get('command'), reply.get('success')) != ('probe', 'get_state', True):
                raise RuntimeError('Invalid Pi response')
        finally:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()


def check_login(pi, work, env, provider):
    """Run only the native readiness check against the original agent directory."""
    agent = pi_namespace.agent_directory()
    pi_transport.load_resource_settings(agent, work, mode='closed')
    result = subprocess.run([pi, 'auth', 'check', '--provider', provider, '--no-refresh'],
        cwd=work, env=dict(env, PI_CODING_AGENT_DIR=str(agent)), capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError('Local Pi authentication is not ready without refresh')
    print('PASS installed Pi auth check (no refresh)', flush=True)


def audit(root, provider=None):
    pi = Path(shutil.which('pi')).resolve(strict=True)
    # Probe the installed Homebrew CLI and its matching SDK, with no npm installs.
    sdk = (pi.parent.parent / 'libexec/bin/pi').resolve(strict=True).parents[1] / 'core/tools'
    node = Path(shutil.which('node')).resolve(strict=True)
    paths = dict(ROOT=root, HOME=root/'home', PUBLIC=root/'public',
                 WORK=root/'work', OUTPUT=root/'work/output')
    home, work = paths['HOME'], paths['WORK']
    for path in (home/'agent', paths['OUTPUT'], paths['PUBLIC'], root/'private'):
        path.mkdir(parents=True)
    (home/'agent/auth.json').write_text('{"fixture":"synthetic"}')
    (root/'private/control').write_text('private')
    (root/'private/unreadable').touch(mode=0)
    (paths['PUBLIC']/'data').write_text('42')
    (work/'inputs').symlink_to(paths['PUBLIC'], target_is_directory=True)
    agent = pi_namespace.agent_directory()
    for name in ('fd', 'rg'):
        if not (agent/'bin'/name).is_file():
            raise RuntimeError(f'Missing installed Pi search helper {name}')
    env = dict(PATH=f'{node.parent}:{agent}/bin:/usr/bin:/bin', HOME=str(home), TMPDIR=str(home),
               PI_CODING_AGENT_DIR=str(home/'agent'), PI_OFFLINE='1')
    if provider:
        check_login(pi, work, env, provider)
    cli = [pi, '--mode', 'rpc', '--no-session', *pi_backend.RESOURCE_FLAGS,
           '--tools', pi_backend.BASE_TOOLS]
    sandbox = ['/usr/bin/sandbox-exec', *(f'-D{k}={v}' for k,v in paths.items()), '-p', PROFILE]
    for mode, prefix in [('host', []), ('sandbox', sandbox)]:
        rpc(prefix + cli, cwd=work, env=env)
        print('PASS', mode, 'Pi get_state', flush=True)
        subprocess.run([*prefix, node, '--input-type=module', '-e', TOOLS, sdk, mode],
                       cwd=work, env=env, timeout=15, check=True)
        trial = paths['PUBLIC']/'trial'
        if mode == 'host':
            trial.unlink()
        if (trial.exists() or (paths['OUTPUT']/'result').read_text() != '43'
                or (paths['PUBLIC']/'data').read_text() != '42'):
            raise RuntimeError('Host output/input verification failed')
        (paths['OUTPUT']/'result').unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-provider', help='Also check local login without sending a prompt')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='scid-pi-') as directory:
        try:
            audit(Path(directory).resolve(), args.local_provider)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            sys.exit(f'INCOMPLETE: {str(error)[:240]}')
