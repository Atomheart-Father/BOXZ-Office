import {appendFileSync, createReadStream, existsSync, mkdirSync, readFileSync, realpathSync, lstatSync, statSync, writeFileSync} from 'node:fs';
import {basename, dirname, join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {createInterface} from 'node:readline';
import {claudeSessionRef, nativeDescriptor} from './office_socket.mjs';
import {reportClaudeUsage} from './office_claude_usage.mjs';
import {handleSerialDelivery, reconnect, captureBatch, authorizeBatch, good, nonempty} from './office_serial_delivery.mjs';
import messages from '../delivery/messages.json' with {type: 'json'};
function exactPrompt(prompt, text) {
  if (!nonempty(prompt)) return false;
  const prefix = '<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\n';
  const suffix = '\n\n</system-reminder>';
  if (!prompt.startsWith(prefix) || !prompt.endsWith(suffix)) return false;
  const body = prompt.slice(prefix.length, -suffix.length);
  return /^Stop hook blocking error from command "[^"\n]+": /.test(body)
    && body.slice(body.indexOf('": ') + 3) === text;
}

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
export const handleClaudeHook = args => handleSerialDelivery({promptMatches: exactPrompt, ...args, claude});

if (import.meta.main ?? (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href)) {
  const mode = process.argv[2];
  let descriptorPath;
  const logWait = reason => {
    if (!descriptorPath || !['wait', 'stop'].includes(mode)) return;
    const dir = join(dirname(descriptorPath), '..', 'logs');
    try {
      mkdirSync(dir, {recursive:true, mode:0o700});
      appendFileSync(join(dir, 'claude-hook.log'),
        `${new Date().toISOString()} ${basename(descriptorPath, '.endpoint.json')} ${process.pid} ${mode} ${JSON.stringify(reason)}\n`, {mode:0o600});
    } catch { /* Diagnostics must not change native hook output. */ }
  };
  try {
    const input = JSON.parse(readFileSync(0, 'utf8'));
    const sessionRef = claudeSessionRef(null, input.session_id);
    descriptorPath = nativeDescriptor(null, 'claude', sessionRef);
    const parent = process.ppid;
    let newest = () => true;
    if (['wait', 'stop'].includes(mode)) {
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
    let result;
    if (mode === 'stop') {
      // The same native Stop must keep the same action parameters across daemon recovery.
      input.terminal_ts ??= Date.now() / 1000;
      let retrying = false;
      const done = await reconnect(args.windowOpen, () => handleClaudeHook({...args, mode: 'observe'}), outcome => {
        if (!outcome?.retryStop) return false;
        if (!retrying) logWait('stop_retry: turn_end');
        retrying = true;
        return true;
      });
      if (!args.windowOpen()) result = {status:'window_closed'};
      else if (done.reason === 'session_or_descriptor' && descriptorPath
          && !lstatSync(descriptorPath, {throwIfNoEntry:false})) process.exit(0);
      else if (done.reason === 'session_or_descriptor') throw Error('stop remains unknown: ' + done.reason);
      // An unsettled receipt must not stop this session from hearing about later mail.
      else if (done.status !== 'finished' && done.reason !== 'no_pending') logWait('stop remains unknown: ' + done.reason);
    }
    // `pending` here means a waiter this one replaces was mid-handoff. Wait for its outcome.
    const run = () => handleClaudeHook({...args, mode: mode === 'stop' ? 'wait' : mode});
    result ??= await run();
    while (result.reason === 'pending' && args.windowOpen()) result = await run();
    logWait(args.windowOpen() ? [result.reason || result.status, result.error].filter(Boolean).join(':') : 'window_closed');
    if (result.status === 'handoff') { process.stderr.write(result.text + '\n'); process.exitCode = 2; }
    if (result.status === 'context') console.log(JSON.stringify({hookSpecificOutput:
      {hookEventName: input.hook_event_name, additionalContext: result.text}}));
  } catch (e) { logWait(e.message); process.stderr.write('Office hook unknown: ' + e.message + '\n'); process.exitCode = 1; }
}
