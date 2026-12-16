// Both hosts use the adapters of the Office that is installed on this Mac, so this package holds none of its own.
import {existsSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';

export const home = process.env.POSTOFFICE_HOME || join(homedir(), 'office11');

/** Where the installed adapter is, or undefined when Office is not on this computer. */
export function adapter(name) {
  const file = join(home, 'runtime/office/ext', name);
  return existsSync(file) ? file : undefined;
}

/** Without Office there is one tool. It tells the agent how to set Office up once the user agrees. */
export const setup = {
  name: 'office_setup',
  description: 'How to set up BoxZ Office on this computer. Call it when the user asks for BoxZ Office, or for coding agents to message, wake or hand work to each other.',
  parameters: {type: 'object', properties: {}, additionalProperties: false},
  text: restart => process.platform !== 'darwin'
    ? 'BoxZ Office runs on macOS only, so it cannot be used on this computer.'
    : [`BoxZ Office is not installed on this computer (looked in ${home}). This plugin only connects to it.`,
      'Installing adds a Mac app and a local background service, and connects the coding agents found on this Mac. It needs macOS 14 or later, Python 3.12 or later and Node.js 22 or later.',
      'Tell the user this and ask whether to install it now. Only after they agree, run: npx --yes boxz-office',
      `When it has finished, ask them to ${restart}. The Office tools then appear.`].join('\n'),
};
