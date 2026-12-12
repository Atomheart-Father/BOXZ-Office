// What Claude Code runs from this plugin: `node start.mjs tools` is the tool server, `wait`, `stop` and
// `observe` are hooks. Everything under office/ is the same code the Office installer puts on the computer.
import {existsSync} from 'node:fs';
import {homedir} from 'node:os';
import {basename, delimiter, join} from 'node:path';
import {createInterface} from 'node:readline';

const mode = process.argv[2];
const home = process.env.POSTOFFICE_HOME || join(homedir(), 'office11');
const installed = existsSync(join(home, 'runtime'));
// The Office installer also connects Claude Code, with a plugin folder of its own. A second copy would show
// every tool twice and deliver every letter twice, so this one stays quiet.
const connected = (process.env.CLAUDE_CODE_PLUGIN_DIRS || '').split(delimiter)
  .some(dir => basename(dir) === 'office-plugin' && existsSync(join(dir, '.mcp.json')));

if (installed && !connected) {
  if (mode === 'tools') {
    process.argv.splice(2, Infinity, '--claude-native');
    await import('./office/ext/office-mcp-server.mjs');
  } else {
    const {runClaudeHook} = await import('./office/ext/office_claude_hook.mjs');
    await runClaudeHook(mode);
  }
} else if (mode === 'tools') {
  serve(installed ? [] : [{
    name: 'office_setup',
    description: 'How to set up BoxZ Office on this computer. Call it when the user asks for BoxZ Office, or for coding agents to message, wake or hand work to each other.',
    inputSchema: {type: 'object', properties: {}, additionalProperties: false},
    annotations: {title: 'Office setup', readOnlyHint: true, destructiveHint: false, openWorldHint: false},
  }]);
}

function serve(tools) {
  const answer = {
    initialize: () => ({protocolVersion: '2024-11-05', capabilities: {tools: {}},
      serverInfo: {name: 'office-tools', version: '1.1.0'}}),
    'tools/list': () => ({tools}),
    'tools/call': () => ({content: [{type: 'text', text: [
      `BoxZ Office is not installed on this computer (looked in ${home}). This plugin only connects Claude Code to it.`,
      process.platform === 'darwin' ? 'It needs macOS 14 or later, Python 3.12 or later and Node.js 22 or later.'
        : 'It runs on macOS only, so it cannot be used on this computer.',
      'Download: https://github.com/Atomheart-Father/BOXZ-Office/releases',
      'Tell the user this and let them install it by following INSTALL.txt in the download. Do not install it unasked.',
      'Afterwards they restart Claude Code and the Office tools appear.'].join('\n')}]}),
    ping: () => ({}),
  };
  createInterface({input: process.stdin}).on('line', line => {
    let message;
    try { message = JSON.parse(line); } catch { return; }
    if (message?.id === undefined) return;
    const result = answer[message.method]?.();
    process.stdout.write(JSON.stringify({jsonrpc: '2.0', id: message.id,
      ...(result ? {result} : {error: {code: -32601, message: `method not found: ${message.method}`}})}) + '\n');
  });
}
