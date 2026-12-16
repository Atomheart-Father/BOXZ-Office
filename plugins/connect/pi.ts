import {existsSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';
import {adapter, home, setup} from './office.mjs';

export default async function connect(pi: any) {
  // The Office installer also connects Pi, with this file. A second copy would deliver every letter twice.
  const agentDir = process.env.PI_CODING_AGENT_DIR || join(homedir(), '.pi/agent');
  if (existsSync(join(agentDir, 'extensions/office-tools.ts'))) return;
  const office = adapter('native_pi_bootstrap.ts');
  // Imported here, not in office.mjs: Pi's own loader reads TypeScript and starts afresh on /reload.
  if (office) return (await import(office)).default(pi, {home});
  pi.registerTool({
    name: setup.name, label: setup.name, description: setup.description, parameters: setup.parameters,
    execute: async () => ({content: [{type: 'text', text: setup.text('type /reload in Pi')}], details: {}}),
  });
}
