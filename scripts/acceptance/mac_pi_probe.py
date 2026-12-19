"""Check the installed Pi with synthetic tool data and optional login readiness."""
import argparse
import json
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile

from scidiscovery.research_loop import mac_pi_sandbox, pi_backend, pi_namespace, pi_tools, pi_transport


TOOLS = r"""
import assert from 'node:assert/strict';
import {lstat, readdir, realpath} from 'node:fs/promises';
import {createRequire} from 'node:module';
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
const require = createRequire(resolve(base, 'read.js'));
const {createJiti} = require('jiti');
const loader = createJiti(resolve(base, 'read.js'), {
  fsCache:false, alias:{typebox:require.resolve('typebox')}
});
const extension = await loader.import(resolve('patch.ts'));
let patchTool;
extension.default({registerTool(tool) { patchTool = tool; }});
assert.equal(patchTool.name, 'apply_patch');
const add = path => patchTool.execute('probe',
  {patch:'*** Begin Patch\n*** Add File: '+path+'\n+patched\n*** End Patch'},
  undefined, undefined, {cwd});
await add('output/patched');
assert.equal(content(await read('output/patched')), 'patched');
await assert.rejects(add('inputs/patch'), /escapes workspace/);
if (mode === 'sandbox') await assert.rejects(add('output/reserved'), denied);
console.log('PASS',mode,'apply_patch output and input protection');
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
  await assert.rejects(write('output/control'), denied);
  await assert.rejects(write('output/reserved'), denied);
  await assert.rejects(write('../home/agent/auth.json'), denied);
  await assert.rejects(read('../home/agent/private'), denied);
  await assert.rejects(bash('mv output renamed'), denied);
  await assert.rejects(bash('/bin/cat ../private/control'), denied);
  await assert.rejects(bash('echo 1 > inputs/trial'), denied);
  console.log('PASS sandbox sibling denied and input protected');
}
for (const result of [await read('../home/agent/auth.json'), await bash('/bin/cat ../home/agent/auth.json')])
  assert.equal(JSON.parse(content(result)).openai.key, 'synthetic');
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
                raise RuntimeError(f'Pi exited before get_state (status {child.wait(timeout=3)})')
            reply = json.loads(line)
            if (reply.get('id'), reply.get('command'), reply.get('success')) != ('probe', 'get_state', True):
                raise RuntimeError('Invalid Pi response')
        finally:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()


def check_login(runtime, work, scratch, provider, *, sandboxed):
    """Only the CLI readiness check receives the real agent directory."""
    agent = pi_namespace.agent_directory()
    pi_transport.load_resource_settings(agent, work, mode='closed')
    prefix = mac_pi_sandbox.prefix(runtime, agent=agent, scratch=scratch, read=[work],
        write=[], protected=[], network=False) if sandboxed else []
    result = subprocess.run([*prefix, runtime.launcher, 'auth', 'check', '--provider', provider,
        '--no-refresh'], cwd=work, env=runtime.environment(agent=agent, scratch=scratch),
        capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError('Local Pi authentication is not ready without refresh')
    print('PASS', 'sandbox' if sandboxed else 'host', 'installed Pi auth check (no refresh)', flush=True)


def check_network(root, host):
    """No Pi account, HTTP payload or model request. Verify the Node resolver and TLS."""
    runtime = mac_pi_sandbox.installed()
    agent, scratch = root/'agent', root/'scratch'
    agent.mkdir()
    scratch.mkdir()
    env = runtime.environment(agent=agent, scratch=scratch)
    sandbox = mac_pi_sandbox.prefix(runtime, agent=agent, scratch=scratch, read=[],
        write=[], protected=[], network=True)
    probe = """
const host = process.argv[1];
const mode = process.argv[2];
let stage = 'DNS';
function fail(error) {
  console.error('FAIL', mode, stage, error.code || 'unknown');
  process.exit(1);
}
require('node:dns').lookup(host, (err, address) => {
  if (err) return fail(err);
  console.log('PASS', mode, stage);
  stage = 'TLS';
  const socket = require('node:tls').connect({host: address, port: 443, servername: host});
  socket.on('error', fail);
  socket.once('secureConnect', () => {
    console.log('PASS', mode, stage);
    socket.destroy();
  });
});
"""
    for label, prefix in [('host', []), ('sandbox', sandbox)]:
        result = subprocess.run([*prefix, runtime.node, '-e', probe, '--', host, label],
            env=env, cwd=scratch, timeout=15)
        if result.returncode:
            raise RuntimeError(f'{label} network preflight failed')


def audit(root, provider=None):
    runtime = mac_pi_sandbox.installed()
    pi, node = runtime.launcher, runtime.node
    sdk = (runtime.installation / 'libexec/bin/pi').resolve(strict=True).parents[1] / 'core/tools'
    work, public, scratch = root/'work', root/'public', root/'tmp'
    agent, output = root/'home/agent', work/'output'
    for path in (agent, output, public, scratch, root/'private'):
        path.mkdir(parents=True)
    (agent/'auth.json').write_text('{"openai":{"type":"api_key","key":"synthetic"}}')
    (agent/'settings.json').write_text('{}')
    (agent/'private').write_text('not granted')
    (output/'control').write_text('protected')
    (root/'private/control').write_text('private')
    (root/'private/unreadable').touch(mode=0)
    (work/'patch.ts').write_text(pi_tools.extension_source())
    (public/'data').write_text('42')
    (work/'inputs').symlink_to(public, target_is_directory=True)
    env = runtime.environment(agent=agent, scratch=scratch)
    if provider:
        check_login(runtime, work, scratch, provider, sandboxed=False)
    cli = [pi, '--mode', 'rpc', '--no-session', *pi_backend.RESOURCE_FLAGS,
           '--tools', pi_backend.BASE_TOOLS]
    sandbox = mac_pi_sandbox.prefix(runtime, agent=agent, scratch=scratch, read=[work, public],
        write=[output], protected=[output/'control', output/'reserved'], network=False)
    for mode, prefix in [('host', []), ('sandbox', sandbox)]:
        if prefix:
            for label, command in [('Bash', ['/bin/bash', '-c', 'exit 0']),
                                   ('Node', [node, '-e', 'require("node:fs")']),
                                   ('Pi CLI', [pi, '--version'])]:
                check = subprocess.run([*prefix, *command], cwd=work, env=env, timeout=10)
                if check.returncode:
                    raise RuntimeError(f'{label} startup failed (status {check.returncode})')
                print('PASS sandbox', label, 'startup', flush=True)
        rpc(prefix + cli, cwd=work, env=env)
        print('PASS', mode, 'Pi get_state', flush=True)
        subprocess.run([*prefix, node, '--input-type=module', '-e', TOOLS, sdk, mode],
                       cwd=work, env=env, timeout=15, check=True)
        trial = public/'trial'
        if mode == 'host':
            trial.unlink()
        if (trial.exists() or (output/'result').read_text() != '43'
                or (public/'data').read_text() != '42'):
            raise RuntimeError('Host output/input verification failed')
        if (public/'patch').exists() or (output/'patched').read_text() != 'patched\n':
            raise RuntimeError('Patch output/input verification failed')
        (output/'patched').unlink()
        (output/'result').unlink()
    if (output/'control').read_text() != 'protected' or (output/'reserved').exists():
        raise RuntimeError('Control write protections failed')
    if provider:
        check_login(runtime, work, scratch, provider, sandboxed=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--tls-host', help='Only check DNS and TLS for this host without credentials')
    modes.add_argument('--local-provider', help='Also check local login without sending a prompt')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='scid-pi-') as directory:
        try:
            root = Path(directory).resolve()
            if args.tls_host:
                check_network(root, args.tls_host)
            else:
                audit(root, args.local_provider)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            sys.exit(f'INCOMPLETE: {str(error)[:240]}')
