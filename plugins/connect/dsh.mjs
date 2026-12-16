import {pathToFileURL} from 'node:url';
import {adapter, home, setup} from './office.mjs';

const file = adapter('office_dsh.mjs');
const office = file && await import(pathToFileURL(file).href);
export const name = 'boxz-office-connect';
export const inject = office?.inject ?? ['tools'];

export function apply(ctx) {
  if (office) return office.apply(ctx, {home});
  ctx.tools.register({
    name: setup.name, description: setup.description, parameters: setup.parameters,
    output: {schema: {type: 'string'}, render: (_args, text) => [{type: 'text', text}]},
    execute: async () => setup.text('quit and reopen DeepSeek Harness'),
  });
}
