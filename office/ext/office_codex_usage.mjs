import {basename} from 'node:path';
import {createHash} from 'node:crypto';
import {RECEIPT, tail} from './office_claude_usage.mjs';

/** Report the session's latest usage records. Core ignores the ones it already has, so a missed turn is caught by the next. */
export async function reportCodexUsage(core, {session_id: session, transcript_path: path}) {
  if (typeof session !== 'string' || typeof path !== 'string') return;
  const rollout = basename(path).replace(/_[\da-f-]{36}\.jsonl$/i, '.jsonl');
  if (!rollout.endsWith(`-${session}.jsonl`)) return;
  const entries = [], receipts = new Map(), models = new Map();
  let turn;
  for (const line of tail(path)) {
    if (!/"(?:turn_context|item_completed|token_usage_record)"/.test(line.slice(0, 300))) continue;
    let row; try { row = JSON.parse(line); } catch { continue; }
    const p = row?.payload, u = p?.usage;
    if (row?.type === 'turn_context') models.set(p?.turn_id, p?.model);
    // A completed Office receipt follows the usage record of the model message that made the call.
    if (p?.type === 'item_completed' && p.turn_id === turn && p.item?.status === 'completed') {
      const ref = p.item.result?.structuredContent?.[RECEIPT[p.item.tool]];
      if (typeof ref === 'string' && ref) receipts.get(entries.at(-1))?.add(ref);
    }
    if (row?.type !== 'token_usage_record' || p?.session_id !== session || p?.thread_id !== session ||
        typeof p?.turn_id !== 'string' || typeof p?.response_id !== 'string' || !p.response_id || !u) continue;
    const values = [u.input_tokens, u.output_tokens, u.cached_input_tokens];
    if (!values.every(n => Number.isSafeInteger(n) && n >= 0)) continue;
    const at = Date.parse(row.timestamp); if (!Number.isFinite(at)) continue;
    turn = p.turn_id;
    const model = models.get(turn) ?? p.model;
    entries.push({entry_id: p.response_id, at: at / 1000, ...(typeof model === 'string' && model ? {model} : {}),
      tokens: {in: values[0], out: values[1], cache: values[2]}});
    receipts.set(entries.at(-1), new Set());
  }
  for (const [entry, refs] of receipts) if (refs.size === 1) [entry.ref] = refs;
  if (entries.length) {
    const recent = entries.slice(-200);
    await core.handle({op: 'usage.record', entries: recent,
      act_key: 'usage:codex:' + createHash('sha256').update(JSON.stringify(recent)).digest('hex')});
  }
}
