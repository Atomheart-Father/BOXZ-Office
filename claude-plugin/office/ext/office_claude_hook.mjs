import {appendFileSync, createReadStream, existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync} from 'node:fs';
import {basename, dirname, join} from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';
import {pathToFileURL} from 'node:url';
import {createInterface} from 'node:readline';
import {claudeHeadless, claudeSessionRef, nativeDescriptor} from './office_socket.mjs';
import {reportClaudeUsage} from './office_claude_usage.mjs';
import {handleSerialDelivery, captureBatch, authorizeBatch, good, nonempty} from './office_serial_delivery.mjs';
import messages from '../delivery/messages.json' with {type: 'json'};

// Claude wraps a wake in text of its own, which can change with any update. The token line is ours.
const carriesWake = (prompt, text) => nonempty(prompt) && prompt.includes(text.split('\n', 1)[0]);

async function receiveLateClaudeWake(client, event, promptMatches) {
  if (event.hook_event_name !== 'UserPromptSubmit' || !nonempty(event.prompt_id)) return false;
  const token = typeof event.prompt === 'string' && event.prompt.match(/\[Office wake ([a-f0-9]{32})\]/)?.[1];
  if (!token) return false;
  const round = await client.roundState(undefined, token);
  if (round?.channel !== 'batch_round' || !round.send_authorized || !['begun', 'unknown'].includes(round.state)
      || round.run_state != null) return false;
  const payload = round.payloads?.find(part => promptMatches(event.prompt, `[Office wake ${token}]\n${part.text}`));
  if (!payload || !(await client.recordAdmission(round.box, token, event.prompt_id))?.recorded) return false;
  return (await client.runBegin(round.box, token, undefined, event.prompt_id, payload.text))?.recorded === true;
}

const mailMarker = /^\[Office mail ([a-f0-9]{32}) ([A-Za-z0-9_-]+) ([A-Za-z0-9_-]+)\]\n/;

async function confirmToolMail(client, event) {
  const path = event.transcript_path, session = event.session_id;
  if (typeof path !== 'string' || basename(path) !== `${session}.jsonl`) return;
  const due = await client.awaitFrames({waitMs: 0, toolMail: true});
  if (!good(due)) return;
  const pending = new Map((due.tool_mail || []).map(receipt => [receipt.text, receipt]));
  async function scan(start) {
    const stream = createReadStream(path, {start});
    const lines = createInterface({input: stream, crlfDelay: Infinity});
    let partial = start > 0;
    try {
      for await (const line of lines) {
        if (partial) { partial = false; continue; }
        if (!line.includes('[Office mail ')) continue;
        let row;
        try { row = JSON.parse(line); } catch { continue; }
        const native = row.attachment;
        if (row.type !== 'attachment' || row.sessionId !== session || native?.type !== 'hook_additional_context'
            || native.hookEvent !== 'PostToolBatch' || !Array.isArray(native.content)) continue;
        for (const text of native.content) {
          const receipt = pending.get(text), match = receipt && mailMarker.exec(text);
          if (!match || receipt.token !== match[1]) continue;
          const {box: unit, token} = receipt, originalTurn = match[3];
          const admitted = await client.recordAdmission(unit, token, originalTurn);
          if (admitted?.recorded && (await client.settle(unit, token, 'accepted', originalTurn))?.state === 'accepted')
            pending.delete(text);
        }
        if (!pending.size) break;
      }
    } finally { lines.close(); stream.destroy(); }
  }
  if (pending.size) {
    try {
      const tail = Math.max(0, statSync(path).size - 64 * 1024);
      await scan(tail);
      if (tail && pending.size) await scan(0);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  for (const frame of due.frames || [])
    if (frame.kind === 'batch_round') await client.wakeAck(frame.unit, frame.due_key, frame.due_version);
}

async function toolMail(client, descriptor, event) {
  if (!nonempty(event.prompt_id) || !/^[A-Za-z0-9_-]+$/.test(event.prompt_id)) return;
  const due = await client.awaitFrames({waitMs: 0});
  const pending = (await client.serialState('read')).state;
  const frame = due?.frames?.find(item => item.kind === 'batch_round' && due.units?.includes(item.unit)
    && !(pending?.unit === item.unit && item.refs?.some(ref => pending.frame?.refs?.includes(ref))));
  if (!frame?.refs?.length) return;
  const unit = Buffer.from(frame.unit).toString('base64url');
  const copy = messages[frame.locale === 'en' ? 'en' : 'zh'];
  const batch = await captureBatch(client, descriptor, frame, 'native_delivery', (token, refs) =>
    `[Office mail ${token} ${unit} ${event.prompt_id}]\n${copy.tool_batch} ${JSON.stringify(refs)}\n${copy.read_instruction}`);
  if (!batch.token) return;
  const permission = await authorizeBatch(client, {...batch, unit:frame.unit}, batch.token);
  if (permission?.allowed === true) return batch.text;
}

const claude = {reportUsage: reportClaudeUsage, confirmToolMail, toolMail, receiveLateWake: receiveLateClaudeWake};
export const handleClaudeHook = args => handleSerialDelivery({promptMatches: carriesWake, ...args, claude});

export async function runClaudeHook(mode) {
  const waits = ['wait', 'stop'].includes(mode);
  let descriptorPath;
  const logWait = reason => {
    if (!descriptorPath || !waits) return;
    const dir = join(dirname(descriptorPath), '..', 'logs');
    try {
      mkdirSync(dir, {recursive:true, mode:0o700});
      appendFileSync(join(dir, 'claude-hook.log'),
        `${new Date().toISOString()} ${basename(descriptorPath, '.endpoint.json')} ${process.pid} ${mode} ${JSON.stringify(reason)}\n`, {mode:0o600});
    } catch { /* Diagnostics must not change native hook output. */ }
  };
  try {
    const input = JSON.parse(readFileSync(0, 'utf8'));
    // A headless run would not start its prompt while this waited. Its Stop hook waits for mail instead.
    if (mode === 'wait' && input.hook_event_name === 'SessionStart' && claudeHeadless()) process.exit(0);
    const sessionRef = claudeSessionRef(null, input.session_id);
    descriptorPath = nativeDescriptor(null, 'claude', sessionRef);
    const parent = process.ppid;
    let newest = () => true;
    if (waits) {
      process.once('SIGTERM', () => { logWait('SIGTERM'); process.exit(143); });
      if (existsSync(descriptorPath)) {
        // Every SessionStart and Stop starts a waiter. The newest one replaces the others.
        const dir = join(dirname(descriptorPath), '.claude-wake'), me = String(process.pid);
        const waiter = join(dir, basename(descriptorPath, '.endpoint.json') + '.waiter');
        mkdirSync(dir, {recursive:true, mode:0o700});
        writeFileSync(waiter, me, {mode:0o600});
        newest = () => { try { return readFileSync(waiter, 'utf8') === me; } catch { return true; } };
      }
    }
    const args = {event: input, descriptorPath, sessionRef, reportWaitError: logWait, hostPid: parent,
      windowOpen: () => parent > 1 && process.ppid === parent && newest()};
    let ended = mode !== 'stop', logged;
    const run = async () => {
      if (!ended) {
        // The same native Stop must keep the same action parameters across daemon recovery.
        input.terminal_ts ??= Date.now() / 1000;
        // An unsettled receipt must not stop this session from hearing about later mail.
        const done = await handleClaudeHook({...args, mode: 'observe'}).catch(error => logWait('stop: ' + error.message));
        if (done?.retryStop || done?.reason === 'session_or_descriptor') return done;
        if (done && done.status !== 'finished' && done.reason !== 'no_pending') logWait('stop remains unknown: ' + done.reason);
        ended = true;
      }
      return handleClaudeHook({...args, mode: mode === 'stop' ? 'wait' : mode});
    };
    let result;
    // A waiter ends when it wakes the session, the window closes or a newer waiter replaces it.
    // Whatever else goes wrong, a session that stopped waiting would never hear of its mail.
    for (let delay = 250; ; delay = Math.min(delay * 2, 30000)) {
      try { result = await run(); }
      catch (error) { if (!waits) throw error; result = {status: 'unknown', reason: error.message}; }
      if (!waits || result.status !== 'unknown' || !args.windowOpen() || !existsSync(descriptorPath)) break;
      const reason = [result.reason, result.error].filter(Boolean).join(':');
      if (reason !== logged) logWait('retry: ' + reason);
      logged = reason;
      await sleep(delay);
    }
    if (existsSync(descriptorPath)) logWait(args.windowOpen() ? result.reason || result.status : 'window_closed');
    if (result.status === 'handoff') { process.stderr.write(result.text + '\n'); process.exitCode = 2; }
    if (result.status === 'context') console.log(JSON.stringify({hookSpecificOutput:
      {hookEventName: input.hook_event_name, additionalContext: result.text}}));
  } catch (e) { logWait(e.message); process.stderr.write('Office hook unknown: ' + e.message + '\n'); process.exitCode = 1; }
}

if (import.meta.main ?? (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href))
  await runClaudeHook(process.argv[2]);
