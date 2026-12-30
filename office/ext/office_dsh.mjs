// DSH native-session adapter. The Office Core remains the owner
// of selection, authorization, durable delivery and settlement.
import {randomUUID} from 'node:crypto';
import {pathToFileURL} from 'node:url';
import {join} from 'node:path';
import {nativeDescriptor, openNativeEndpoint, createOfficeSocket, isReconnectRefusal, requestJoin, resolveLocale, sameEndpoint, temporaryWorker} from './office_socket.mjs';
import {toolSpecs} from './office_tool_spec.mjs';
import {createOfficeTools, validateArgs} from './office_tools.mjs';
import {renderToolResult} from './office_result.mjs';
import {createRoundClient, isTransient, releaseVersion} from './office_round.mjs';
import {createWakeLoop, hostMonitorStore} from './office_wake_loop.mjs';
import {hostError, httpStatus, sessionGuide, receiptRef, reportSkill, typedSkill, usageEntry} from './office_host.mjs';

export const name = 'office-dsh';
export const inject = ['agents', 'sessions', 'sessionPersistence', 'tools', 'systemPrompt'];
const recordType = 'plugin:office/receipt';
// DSH 0.4 puts one more prefix on the records of a session made before it.
const isReceipt = type => type === recordType || type === `plugin:${recordType}`;

export function dshMissingReceiptCandidates(events) {
  const saved = new Set(), missing = new Map();
  let active;
  for (const {type, data} of events) {
    if (isReceipt(type)) {
      if (data?.harnessRef) saved.add(data.harnessRef);
    } else if (type === 'turn/start') {
      active = Number.isInteger(data?.turn) ? {turn:data.turn, ids:[]} : undefined;
    } else if (active && type === 'turn/end' && data?.turn === active.turn) {
      if (typeof data.reason?.kind === 'string' && data.reason.kind)
        for (const id of active.ids) missing.set(id, {aborted:data.reason.kind !== 'completed'});
      active = undefined;
    } else if (active && type === 'user/message' && data?.source?.kind === 'office-mail'
        && typeof data.id === 'string' && data.id) {
      active.ids.push(data.id);
    }
  }
  for (const id of saved) missing.delete(id);
  return missing;
}

export function dshOfficeReceipts(events) {
  const receipts = [], endings = new Map();
  // Native turn/end is durable even if the SessionStore closes before Office's end write.
  // Walk backward so a receipt only sees an end in its own occurrence of the turn.
  for (let index = events.length - 1; index >= 0; index--) {
    const {type, data} = events[index];
    if (type === 'turn/end' && Number.isInteger(data?.turn) && typeof data.reason?.kind === 'string') {
      endings.set(data.turn, {type:'agent_settled', aborted:data.reason.kind !== 'completed'});
    } else if (type === 'turn/start') {
      endings.delete(data?.turn);
    } else if (isReceipt(type) && data) {
      const end = !data.done && !data.end && endings.get(data.nativeTurn);
      receipts.push({type:'custom', customType:'office.receipt', data:end ? {...data, end} : data});
    }
  }
  return receipts.reverse();
}

// A native step ends after its tool results settle. Keep only that step's usage and receipt references.
export function createDshUsageObserver(report) {
  let pending;
  return ({type, data, time, surfaceOp}) => {
    if (type !== 'assistant/message' && type !== 'tool/result' && type !== 'step/end') return;
    const {turn, step, message, usage} = data;
    if (type === 'assistant/message') {
      pending = undefined;
      if (surfaceOp !== 'append' || message?.source?.kind !== 'model' || !message.id || !Number.isFinite(time)) return;
      const entry = usageEntry({id:message.id, at:time / 1000, model:message.source.model, input:usage?.inputTokens,
        cacheWrite:usage?.cacheWriteTokens, output:usage?.outputTokens, cache:usage && (usage.cacheReadTokens ?? 0)});  // DSH omits it when nothing was cached
      if (!entry) return;
      const calls = new Map();
      for (const block of message.content) {
        if (block.type === 'tool-call') calls.set(block.id, block.name);
      }
      pending = {turn, step, calls, refs: new Set(), entry};
      return;
    }
    if (!pending || pending.turn !== turn || pending.step !== step) return;
    if (type === 'step/end') {
      const {entry, refs} = pending;
      pending = undefined;
      if (refs.size === 1) entry.ref = refs.values().next().value;
      report([entry], `usage:dsh:${entry.entry_id}`);
    } else if (type === 'tool/result' && surfaceOp === 'append' && message?.isError === false) {
      const callId = message.toolCallId;
      if (!pending.calls.has(callId) || message.source?.kind !== 'tool' || message.source.callId !== callId) return;
      const ref = receiptRef(pending.calls.get(callId), message.content[0]?.text);
      if (ref) pending.refs.add(ref);
    }
  };
}

export function turnOutcome(reason) {
  if (reason?.kind === 'completed') return 'completed';
  if (reason?.kind === 'error') return 'failed';
  if (reason?.kind === 'aborted' && reason.reason?.kind === 'user') return 'cancelled';
  return 'interrupted';
}

/** DSH 0.3 moved this function from dsh-session to dsh-session-store. */
export async function recordWriter() {
  for (const name of ['dsh-session-store', 'dsh-session']) {
    const file = join(process.resourcesPath, 'app.asar/dsh/node_modules/@deepseek-ai', name, 'lib/index.js');
    const {appendPluginRecord} = await import(pathToFileURL(file).href).catch(() => ({}));
    if (appendPluginRecord) return appendPluginRecord;
  }
}

export async function apply(ctx, config) {
  if (temporaryWorker()) return;
  if (!config?.home) throw new Error('Office home must be explicit');
  const appendPluginRecord = await recordWriter();
  const active = new Map(), newcomers = new Map(), retiring = new Set(), watchers = new Map(), registered = new WeakMap();
  let unloading = false;
  const locale = () => resolveLocale(config.home);
  const specs = () => toolSpecs(locale());
  const joinTool = toolSpecs('en').find(spec => spec.name === 'office_request_create');
  const joinSpec = () => specs().find(spec => spec.name === 'office_request_create');
  const version = releaseVersion(import.meta.url)?.version ?? null;

  function register(agent, spec, call) {
    return agent.ctx.tools.register({
      name:spec.name, description:spec.description, parameters:spec.parameters,
      output:{schema:{type:'object',additionalProperties:true}, render:(_args,value) => renderToolResult(value,locale()).content},
      execute:async args => {
        const result = await call(args);
        const rendered = renderToolResult(result,locale());
        if (rendered.isError) throw new Error(rendered.content.map(c => c.text || '').join('\n'));
        return result;
      },
    });
  }

  /** Before a new connection registers its own: DSH refuses the same tool name twice in a session. */
  function unregister(agent) {
    for (const remove of registered.get(agent) ?? []) remove();
    registered.delete(agent);
  }

  function mount(agent) {
    const ref = String(agent.id);
    const prior = newcomers.get(ref);
    if (unloading || prior?.agent === agent || !nativeDescriptor(config.home, 'dsh', ref)) return;
    prior?.remove();
    const remove = register(agent, joinSpec(), async args => {
      if (ctx.agents.get(agent.id) !== agent) throw new Error('session unavailable');
      attach(agent);
      const office = active.get(ref)?.office;
      if (office) {
        const result = await office.callTool(joinTool.name, args);
        if (!isReconnectRefusal(result)) return result;
        await detach(agent);
      }
      const invalid = validateArgs(joinTool, args);
      if (invalid) return invalid;
      if (args.kind !== 'join')
        throw new Error(locale() === 'zh' ? '请先提交 Office 接入申请：kind 填 join，并填写 reason。' : 'Join Office first with kind: join and a reason.');
      const result = await requestJoin(config.home, {surface:'dsh', ref}, args.reason);
      if (result?.ok && ctx.agents.get(agent.id) === agent) attach(agent);
      return result;
    });
    newcomers.set(ref, {agent, remove});
    attach(agent);
  }

  function attach(agent) {
    const ref = String(agent.id);
    if (unloading || active.has(ref) || retiring.has(ref)) return;
    const endpoint = openNativeEndpoint(config.home, 'dsh', ref);
    if (!endpoint.ok) return;
    const session = ctx.sessions.get(agent.id);
    if (!session) return;
    const client = createRoundClient({socketPath:endpoint.socketPath, tokenFile:endpoint.tokenFile});
    const socket = createOfficeSocket({socketPath:endpoint.socketPath, tokenFile:endpoint.tokenFile});
    const office = createOfficeTools({endpoint:endpoint.endpoint, core:socket, locale});
    unregister(agent);
    const removers = [];
    registered.set(agent, removers);
    for (const spec of specs()) if (spec.name !== joinTool.name) removers.push(register(agent, spec, args => office.callTool(spec.name,args)));
    const guide = sessionGuide(locale);
    void guide.ask(socket);
    removers.push(agent.ctx.systemPrompt.section({name:'office', order:agent.ctx.systemPrompt.getSectionOrder('MCP_SERVERS'), interpolate:false, text:guide.text}));
    let chain = Promise.resolve(), pendingId = '', completedTurn, turnActive = false;
    const officeTurns = new Map();
    let resumePending = agent.inbox.nextTurn.some(message => message.source?.kind === 'office-mail');
    let pendingEnds;
    const enqueue = fn => chain = chain.then(fn).catch(e => console.error('Office DSH:', e));
    const current = () => active.get(ref)?.agent === agent && ctx.agents.get(agent.id) === agent;
    const diagFailure = message => console.error('Office DSH:', message);
    const host = {
      sessionRef: () => ref,
      instanceId: () => `dsh:${endpoint.endpoint.instance}@${ref}`,
      acceptWhileBusy: true, conditionalOwner: true, restoreAdmission: true,
      monitor: hostMonitorStore(endpoint, diagFailure),
      ownerRegistered: () => {
        if (!current()) return;
        if (resumePending && agent.inbox.nextTurn.some(item => item.source?.kind === 'office-mail')) {
          resumePending = false;
          agent.steer({id:randomUUID(), role:'user', content:[{type:'text',text:'Resume the queued Office delivery.'}],
            source:{kind:'office-resume'}});
        }
      },
      beforeBegin: () => { if (!current()) throw new Error('session unavailable'); },
      recoverLateReceipts: async () => {
        if (!current()) return false;
        pendingEnds ??= dshMissingReceiptCandidates(session.snapshotEvents());
        for (const nativeRef of pendingEnds.keys()) {
          if (!current()) return false;
          const result = await client.endNative(nativeRef);
          if (isTransient(result)) continue;
          if (result?.ok === false) diagFailure(`endNative recovery refused: ${result.code || 'unknown'}`);
          if (!(result?.recorded?.length)) {
            // The native run was never registered with Core (begun/unknown). Reuse the
            // existing late-start path; only onRetry-marked transients stay pending.
            let retry = false;
            if (await loop.lateNativeStart(nativeRef, {}, {ended:true, onRetry:() => { retry = true; }})) {
              await loop.agentSettled({nativeId:nativeRef, aborted: pendingEnds.get(nativeRef).aborted}, {});
            } else if (retry) continue;
            else diagFailure(`late-start recovery has no pending Core run: ${nativeRef}`);
          }
          pendingEnds.delete(nativeRef);
        }
        const claimRetry = [...officeTurns.values()].some(claim => claim.retry) && await enqueue(async () => {
          for (const claim of officeTurns.values()) if (claim.retry) await recoverClaim(claim);
          return [...officeTurns.values()].some(claim => claim.retry);
        });
        return pendingEnds.size > 0 || claimRetry;
      },
      receiptEntries: () => dshOfficeReceipts(session.snapshotEvents()),
      receiptFromCore: true,
      saveReceipt: async receipt => {
        if (!current() && receipt.done && receipt.end) return;
        const nativeTurn = officeTurns.get(receipt.harnessRef)?.turn;
        const data = Number.isInteger(nativeTurn) ? {...receipt, nativeTurn} : receipt;
        appendPluginRecord(session, recordType, JSON.parse(JSON.stringify(data)));
        await ctx.sessionPersistence.flush();
      },
      triggerTurn: async text => {
        if (!current()) throw Object.assign(new Error('session unavailable'), {notSent:true});
        const id = randomUUID();
        if (!await loop.submittedExact(text, {}, id)) throw Object.assign(new Error('admission refused'), {notSent:true});
        if (!current()) throw Object.assign(new Error('session unavailable'), {notSent:true});
        pendingId = id;
        const message = {id, role:'user', content:[{type:'text', text}], source:{kind:'office-mail'}};
        if (turnActive || agent.status === 'running') agent.steer(message);
        else agent.followup(message);
        await ctx.sessionPersistence.flush();
      },
    };
    async function recoverClaim(claim) {
      claim.retry = false;
      if (await loop.lateNativeStart(claim.id, {}, {ended:!!claim.end, onRetry:() => { claim.retry = true; }})) {
        if (claim.end) await finish(claim, claim.end);
      } else if (!claim.retry) officeTurns.delete(claim.id);
    }
    async function finish(claim, event) {
      officeTurns.delete(claim.id);
      loop.turnClosed(String(event.data.turn));
      await loop.agentSettled({nativeId:claim.id, aborted:event.data.reason?.kind !== 'completed'}, {});
    }
    const loop = createWakeLoop({client, box:endpoint.endpoint.actor, host, diagFailure});
    async function observe(event) {
      const turnId = `${ref}:${event.data.turn}`;
      const start = event.type === 'turn/start';
      turnActive = start;
      const reason = event.data.reason;
      const outcome = turnOutcome(reason);
      const failed = outcome === 'failed' ? {...httpStatus(reason.error?.status), ...hostError(reason.error?.code, reason.error?.message)} : {};
      completedTurn = !start && outcome === 'completed' ? turnId : undefined;
      void guide.ask(socket);
      await loop.reportMonitor([start ? 'turn_start' : 'turn_end', event.time / 1000,
        {turn_id:turnId, act_key:`dsh:${ref}:${event.seq}`, ...(start ? {process_pid:process.pid} : {outcome, ...failed})}]);
    }
    function tool({type, data, time}) {
      const start = type === 'tool/call';
      void client.hostEvent(start ? 'tool_start' : 'tool_end', time / 1000, {turn_id:`${ref}:${data.turn}`,
        native_id:start ? data.callId : data.message?.toolCallId,
        ...(start ? {process_pid:process.pid, tool_name:data.name} : {outcome:data.message?.isError ? 'error' : 'ok'})});
      let input;
      if (start) try { input = JSON.parse(data.arguments); } catch { /* not an object: no Skill in it */ }
      if (start) reportSkill(client, data.name, input, time / 1000, {turn_id:`${ref}:${data.turn}`, native_id:data.callId});
    }
    async function idle() {
      if (!completedTurn || ctx.agents.get(agent.id) !== agent ||
          agent.status !== 'idle' || agent.inbox.hasPending) return;
      const turn = completedTurn;
      completedTurn = undefined;
      await loop.reportMonitor(['session_idle', Date.now() / 1000,
        {native_id:turn, process_pid:process.pid, act_key:`dsh:idle:${turn}`}]);
    }
    const observeUsage = createDshUsageObserver((entries, key) => enqueue(() => loop.reportUsage(entries, key)));
    active.set(ref, {agent, session, endpoint:endpoint.endpoint, loop, client, socket, office, enqueue, observe, tool, observeUsage, idle, recoverSteers,
      claimed: async (message, turn) => {
        if (message?.source?.kind !== 'office-mail' || officeTurns.has(message.id)) return;
        const claim = {id:message.id, turn};
        officeTurns.set(message.id, claim);
        if (message.id === pendingId) { pendingId = ''; await loop.agentStart({}); }
        else {
          await recoverClaim(claim);
          if (claim.retry) loop.retryReceipts();
        }
      },
      ended: async event => {
        for (const claim of officeTurns.values()) if (claim.turn === event.data.turn) {
          if (claim.retry) claim.end = event;
          else await finish(claim, event);
        }
      }});
    watchGeneration(agent, ref);
    enqueue(() => client.hostEvent('loaded', Date.now() / 1000, {version}));
    void loop.start({});
    setTimeout(recoverSteers, 0);
    let recoveredSteers = false;
    function recoverSteers() {
      if (recoveredSteers) return;
      recoveredSteers = true;
      if (!agent.inbox.nextStep.some(message => message?.source?.kind === 'office-mail')) return;
      // A killed process may leave a durable next-step steer. Wake the resumed driver with
      // the existing resume steer; the pending mail is claimed at the next native step.
      agent.steer({id:randomUUID(), role:'user', content:[{type:'text',text:'Resume the queued Office delivery.'}],
        source:{kind:'office-resume'}});
    }
  }

  function watchGeneration(agent, ref) {
    if (watchers.has(ref)) return;
    const timer = setInterval(() => {
      const item = active.get(ref);
      if (!item || item.agent !== agent) {
        clearInterval(timer);
        watchers.delete(ref);
        return;
      }
      const next = openNativeEndpoint(config.home, 'dsh', ref);
      if (!next.ok || sameEndpoint(item.endpoint, next.endpoint)) return;
      clearInterval(timer);
      watchers.delete(ref);
      detach(agent).then(() => attach(agent)).catch(e => console.error('Office DSH:', e));
    }, 500);
    timer.unref?.();
    watchers.set(ref, timer);
  }

  ctx.on('agent/created', ({agent}) => mount(agent));
  ctx.on('agent/inbox/claimed', ({agent,message,turn}) => {
    const item = active.get(String(agent.id));
    if (item?.agent === agent) item.enqueue(() => item.claimed(message,turn));
  });
  ctx.on('agent/status', ({agent,status}) => {
    const item = active.get(String(agent.id));
    if (item?.agent !== agent) return;
    item.recoverSteers?.();
    if (status === 'idle') item.enqueue(() => item.idle());
  });
  ctx.on('session/event', (session,event) => {
    const item = active.get(String(session.header.id));
    if (item?.session !== session) return;
    item.observeUsage(event);
    if (event.type === 'turn/start' || event.type === 'turn/end') item.enqueue(async () => {
      if (event.type === 'turn/end') await item.ended(event);
      await item.observe(event);
    });
    else if (event.type === 'tool/call' || event.type === 'tool/result') item.enqueue(() => item.tool(event));
    else if (event.type === 'compaction/end' && !event.data.error)
      item.enqueue(() => item.client.hostEvent('compacted', event.time / 1000, {act_key:`dsh:${session.header.id}:${event.seq}`}));
    else if (event.type === 'user/message') item.enqueue(() => reportSkill(item.client, 'skill', typedSkill(event.data.content), event.time / 1000, {}));
  });
  function detach(agent) {
    const ref = String(agent.id), item = active.get(ref);
    if (item?.agent !== agent) return;
    const timer = watchers.get(ref);
    if (timer) clearInterval(timer);
    watchers.delete(ref);
    active.delete(ref);
    retiring.add(ref);
    const at = Date.now() / 1000;
    return item.enqueue(async () => {
      try {
        await item.loop.reportMonitor(['session_end', at, {act_key:`dsh:session_end:${ref}:${at}`}]);
      } finally {
        item.loop.stop();
        try { await item.socket.close(); }
        finally {
          retiring.delete(ref);
          const next = unloading ? undefined : ctx.agents.get(agent.id);
          if (next && next !== agent) attach(next);
        }
      }
    });
  }

  ctx.on('agent/disposed', ({agent}) => {
    const ref = String(agent.id);
    const newcomer = newcomers.get(ref);
    if (newcomer?.agent === agent) { newcomer.remove(); newcomers.delete(ref); }
    detach(agent);
  });
  for (const agent of ctx.agents.list()) mount(agent);
  ctx.effect(() => () => {
    unloading = true;
    for (const {remove} of newcomers.values()) remove();
    newcomers.clear();
    for (const item of active.values()) { unregister(item.agent); detach(item.agent); }
  });
}
