import {basename} from 'node:path';
import {createHash} from 'node:crypto';
import {tail} from './office_claude_usage.mjs';
import {receiptRef, usageEntry} from './office_host.mjs';

/** Report the session's latest usage records. Core ignores the ones it already has, so a missed turn is caught by the next. */
export async function reportCodexUsage(core, {session_id: session, transcript_path: path}) {
  if (typeof session !== 'string' || typeof path !== 'string') return;
  const rollout = basename(path).replace(/_[\da-f-]{36}\.jsonl$/i, '.jsonl');
  if (!rollout.endsWith(`-${session}.jsonl`)) return;
  const entries = [], receipts = new Map(), models = new Map();
  let turn, compacted;
  for (const line of tail(path)) {
    // The row that replaces the history can be megabytes long; its time is at the start.
    const at = /^\{"timestamp":"([^"]+)".{0,40}"type":"compacted"/.exec(line.slice(0, 200))?.[1];
    if (at) { compacted = Date.parse(at) / 1000; continue; }
    if (!/"(?:turn_context|item_completed|token_usage_record)"/.test(line.slice(0, 300))) continue;
    let row; try { row = JSON.parse(line); } catch { continue; }
    const p = row?.payload, u = p?.usage;
    if (row?.type === 'turn_context') models.set(p?.turn_id, p?.model);
    // A completed Office receipt follows the usage record of the model message that made the call.
    if (p?.type === 'item_completed' && p.turn_id === turn && p.item?.status === 'completed') {
      const ref = receiptRef(p.item.tool, p.item.result?.structuredContent);
      if (ref) receipts.get(entries.at(-1))?.add(ref);
    }
    if (row?.type !== 'token_usage_record' || p?.session_id !== session || p?.thread_id !== session ||
        typeof p?.turn_id !== 'string' || typeof p?.response_id !== 'string' || !p.response_id || !u) continue;
    const entry = usageEntry({id: p.response_id, at: Date.parse(row.timestamp) / 1000, model: models.get(p.turn_id) ?? p.model,
      input: u.input_tokens, output: u.output_tokens, cache: u.cached_input_tokens});
    if (!entry) continue;
    turn = p.turn_id;
    entries.push(entry);
    receipts.set(entry, new Set());
  }
  if (compacted) await core.handle({op: 'host.event', kind: 'compacted', ts: compacted, act_key: `codex:compacted:${session}:${compacted}`});
  for (const [entry, refs] of receipts) if (refs.size === 1) [entry.ref] = refs;
  if (entries.length) {
    const recent = entries.slice(-200);
    await core.handle({op: 'usage.record', entries: recent,
      act_key: 'usage:codex:' + createHash('sha256').update(JSON.stringify(recent)).digest('hex')});
  }
}
