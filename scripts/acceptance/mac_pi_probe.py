"""Check the installed Pi with synthetic tool data and optional login readiness."""
import argparse
import json
from pathlib import Path
import selectors
import shutil
import os
import subprocess
import sys
import tempfile

from scidiscovery.research_loop import pi_backend, pi_namespace, pi_tools, pi_transport


TOOLS = r"""
import assert from 'node:assert/strict';
import {lstat, readdir, realpath} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
const [base] = process.argv.slice(1);
const mode = 'host';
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
assert.ok((await readdir('..')).includes('private'));
assert.ok((await lstat('../private')).isDirectory());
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
console.log('PASS',mode,'apply_patch output and workspace path checks');
const secret = '../private/control';
await assert.rejects(bash('/bin/cat ../private/unreadable'), denied);
console.log('PASS host Pi Bash reports permission denial');
assert.equal(content(await read(secret)), 'private');
assert.equal(content(await bash('/bin/cat ../private/control')), 'private');
await write('inputs/trial');
for (const result of [await read('../fixture/agent/auth.json'), await bash('/bin/cat ../fixture/agent/auth.json')])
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


def audit(root, provider=None):
    pi = Path(shutil.which('pi')).resolve(strict=True)
    node = Path(shutil.which('node')).resolve(strict=True)
    sdk = (pi.parent.parent / 'libexec/bin/pi').resolve(strict=True).parents[1] / 'core/tools'
    work, public, scratch = root/'work', root/'public', root/'tmp'
    agent, output = root/'fixture/agent', work/'output'
    for path in (agent, output, public, scratch, root/'private'):
        path.mkdir(parents=True)
    if provider:
        pi_transport.load_resource_settings(pi_namespace.agent_directory(), work, mode='closed')
        subprocess.run([pi, 'auth', 'check', '--provider', provider, '--no-refresh'],
                       cwd=work, capture_output=True, check=True, timeout=10)
        print('PASS host Pi auth check (no refresh)')
    (agent/'auth.json').write_text('{"openai":{"type":"api_key","key":"synthetic"}}')
    (agent/'settings.json').write_text('{}')
    (root/'private/control').write_text('private')
    (root/'private/unreadable').touch(mode=0)
    (work/'patch.ts').write_text(pi_tools.extension_source())
    (public/'data').write_text('42')
    (work/'inputs').symlink_to(public, target_is_directory=True)
    env = dict(HOME=str(scratch), TMPDIR=str(scratch), PI_CODING_AGENT_DIR=str(agent),
               PATH=f"{pi_namespace.agent_directory()/'bin'}:{os.environ['PATH']}", PI_OFFLINE='1')
    rpc([pi, '--mode', 'rpc', '--no-session', *pi_backend.RESOURCE_FLAGS,
         '--tools', pi_backend.BASE_TOOLS], cwd=work, env=env)
    print('PASS host Pi get_state', flush=True)
    subprocess.run([node, '--input-type=module', '-e', TOOLS, sdk],
                   cwd=work, env=env, timeout=15, check=True)
    if (public/'trial').read_text() != '42':
        raise RuntimeError('Expected host write through the input link')
    print('BOUNDARY host tools can write through input links')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-provider', help='Check local login without sending a prompt')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='scid-pi-') as directory:
        audit(Path(directory).resolve(), args.local_provider)
