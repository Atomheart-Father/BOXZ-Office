import {randomUUID} from 'node:crypto';
import {basename, dirname, join, resolve} from 'node:path';
import {sessionIdentity, piEndpointIdentity} from './office_pi_session.mjs';
import {readDescriptor, createRoundClient, releaseVersion} from './office_round.mjs';
import officePiTools from './office_pi_tools.ts';
import {createWakeLoop, hostMonitorStore} from './office_wake_loop.mjs';
import {officeHome} from './office_socket.mjs';
import {TOOL_NAMES} from './office_tool_spec.mjs';
import TOOL_TEXT from './office_tool_text.json' with { type: 'json' };

// One installed native Pi extension. Providers, settings, themes and sessions
// remain Pi's; this extension adds the Office tools and its native mail lifecycle.
export default async function nativeOffice(pi: any, options: {home?: string} = {}) {
  const home = officeHome(options.home);
  process.env.POSTOFFICE_HOME = home;
  /** This session's own file. Pi's bash passes PI_SESSION_FILE to every child, so a Pi started
   *  there without a session would otherwise answer to its parent's seat. */
  const sessionRefOf = (ctx: any): string => {
    try { return String(ctx?.sessionManager?.getSessionFile?.() || ''); } catch { return ''; }
  };
  // Only an endpoint that names this very session is used. Pi creates the session file late, so an
  // endpoint that cannot be checked yet is kept; only one that belongs to another session is dropped.
  const deliveredEndpoint = (ctx: any) => {
    const file = process.env.OFFICE_ENDPOINT_FILE || '', session = sessionRefOf(ctx);
    const d: any = file && session ? readDescriptor(file) : null;
    return d?.hostSessionRef ? {match: piEndpointIdentity(home, file, session, d), box: String(d.actor || '')}
      : {match: 'unknown', box: ''};
  };
  const boxForSession = (ctx: any): string => {
    const {match, box} = deliveredEndpoint(ctx);
    return match === 'same' ? box : '';
  };
  const keepDeliveredEndpoint = (_event: unknown, ctx: any) => {
    if (['different', 'invalid'].includes(deliveredEndpoint(ctx).match)) delete process.env.OFFICE_ENDPOINT_FILE;
  };
  // Session data is only a descriptor filename hint; the live socket remains the authority.
  const prepareSessionEndpoint = async (ctx: any, selected = "", gen?: number) => {
    const entries = ctx?.sessionManager?.getBranch?.() || [];
    const hint = [...entries].reverse().find((e: any) => e.type === 'custom' && e.customType === 'office.endpoint')?.data?.file;
    const id = String(ctx?.sessionManager?.getSessionId?.() || '');
    const candidate = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id) ? join(home, 'sock', `pi-${id}.endpoint.json`) : '';
    const supplied = selected || process.env.OFFICE_ENDPOINT_FILE || '';
    const file = supplied || (typeof hint === 'string' && /^[A-Za-z0-9_.-]+\.endpoint\.json$/.test(hint)
      ? join(home, 'sock', hint) : candidate);
    if (!file || resolve(dirname(file)) !== resolve(home, 'sock')) return;
    const d = readDescriptor(file), session = sessionRefOf(ctx);
    if (!d || !session || piEndpointIdentity(home, file, session, d) !== 'same') return;
    const client = createRoundClient({socketPath: d.socketPath, tokenFile: d.tokenFile});
    let who: any;
    try { who = await client.context(); } finally { client.close(); }
    if ((gen !== undefined && gen !== surfaceGen) || !who || who.ok === false || who.actor !== d.actor
        || sessionIdentity(sessionRefOf(ctx), session) !== 'same') return;
    process.env.OFFICE_ENDPOINT_FILE = file;
    if (hint !== basename(file)) pi.appendEntry('office.endpoint', {file: basename(file)});
    return true;
  };
  pi.on('session_start', keepDeliveredEndpoint);
  pi.on('before_agent_start', keepDeliveredEndpoint);
  const wireBoundFeatures = (host: any = pi, initialCtx?: any) => {
  // A host without one of these events only loses that safe point.
  const on = (name: any, fn: (event: any, ctx: any) => unknown) => { try { host.on(name, fn); } catch { } };
  for (const event of ['tool_result', 'turn_end', 'agent_end']) on(event, keepDeliveredEndpoint);
  let wakeLoop: ReturnType<typeof createWakeLoop> | null = null;
  let hostEvents: ((kind: string, at: number, fields: any) => any) | null = null;
  let hostClient: any = null;
  let currentTurnId = '';
  const toolsInFlight = new Map<string, {turnId: string; v: number; last: string;
    started?: Promise<any>; ending?: Promise<void>; outcome?: 'ok' | 'error'}>();
  let wakeLoopIdentity = '';
  const loadedVersion = releaseVersion(import.meta.url);
  const stopWakeLoop = () => {
    hostEvents = null;
    hostClient = null;
    currentTurnId = '';
    toolsInFlight.clear();
    try { if (wakeLoop) wakeLoop.stop(); } catch { }
    wakeLoop = null;
    wakeLoopIdentity = '';
  };
  const startWakeLoop = (ctx: any) => {
    const box = boxForSession(ctx);
    if (!box) { stopWakeLoop(); return; }
    const endpointPath = process.env.OFFICE_ENDPOINT_FILE || '';
    const desc: any = readDescriptor(endpointPath);
    if (!desc) return;
    const identity = JSON.stringify([box, desc.bindingId, desc.generation, desc.instance,
      desc.hostSessionRef, desc.socketPath, desc.tokenFile, desc.authorityRef]);
    if (wakeLoop && wakeLoopIdentity === identity) return;
    stopWakeLoop();
    const client: any = createRoundClient({socketPath: desc.socketPath, tokenFile: desc.tokenFile});
    try {
      wakeLoop = createWakeLoop({
        client,
        box,
        host: {
          monitor: hostMonitorStore({path:endpointPath, endpoint:desc}),
          restoreAdmission: true,
          conditionalOwner: true,
          receiptEntries: (eventCtx: any) => eventCtx?.sessionManager?.getBranch?.(),
          saveReceipt: (receipt: any) => host.appendEntry('office.receipt', receipt),
          canWake: () => ctx.isIdle?.() !== false,
          toolBoundary: true,
          triggerTurn: async (batchText: string, details: Record<string, unknown>) => {
            host.sendMessage({customType: 'office-wake', content: batchText, display: true, details},
              {triggerTurn: true, deliverAs: 'followUp'});
          },
          sessionRef: () => sessionRefOf(ctx),
          instanceId: (eventCtx: any) => {
            const id = eventCtx?.sessionManager?.getSessionId?.() || sessionRefOf(eventCtx) || `pid-${process.pid}`;
            return `pi:${id}@${eventCtx?.cwd || process.cwd()}`;
          },
        },
      });
      wakeLoopIdentity = identity;
      const loop = wakeLoop;
      hostEvents = (kind, at, fields) => (kind === 'quota' || kind === 'turn_end') && fields.act_key
        ? loop.reportMonitor([kind, at, fields]) : client.hostEvent(kind, at, fields);
      hostClient = client;
      observe('loaded', { fields: { version: loadedVersion?.version ?? null } });
      void Promise.resolve(loop.start(ctx)).catch(() => { });
    } catch { wakeLoop = null; }
  };
  // Reporting what Pi did never changes the turn itself.
  const reported = async (send: () => any) => { try { return await send(); } catch { } };
  const observe = (kind: string, ev: any): Promise<any> | undefined => {
    const source = hostEvents;
    const fields = {...ev.fields, turn_id: ev.turnId || undefined, native_id: ev.nativeId || undefined, attempt_id: ev.attemptId || undefined};
    return source ? reported(() => source(kind, Number.isFinite(ev.ts) ? ev.ts : Math.floor(Date.now() / 1000), fields)) : undefined;
  };
  // Pi keeps its PID across a reload, so the run id, not the process, identifies a turn.
  let runId = '';
  let finalMessage: any;
  on('agent_start', () => { runId = `pi-run-${randomUUID()}`; currentTurnId = ''; finalMessage = undefined; });
  on('turn_start', async (event: any) => {
    if (!runId) return;
    const idx = Number.isFinite(event?.turnIndex) ? event.turnIndex : 0;
    currentTurnId = `${runId}:${idx}`;
    await observe('turn_start', {turnId:currentTurnId, ts:Number.isFinite(event?.timestamp) ? event.timestamp / 1000 : Date.now() / 1000,
      fields:{act_key:`pi:turn_start:${currentTurnId}`, process_pid:process.pid}});
  });
  on('tool_execution_start', (event: any) => {
    const id = String(event?.toolCallId || '');
    if (!id || !currentTurnId || !hostEvents) return;
    const turnId = currentTurnId;
    toolsInFlight.set(id, {turnId, v: 0, last: '', started: observe('tool_start', {turnId, nativeId: id,
      fields:{process_pid:process.pid, ...(typeof event?.toolName === 'string' ? {tool_name:event.toolName} : {})}})});
  });
  on('tool_execution_update', (event: any) => {
    const id = String(event?.toolCallId || '');
    const tool = toolsInFlight.get(id);
    if (!tool || tool.outcome) return;
    let sig: string;
    try { sig = JSON.stringify(event?.partialResult ?? null); } catch { sig = String(event?.partialResult); }
    if (sig === tool.last) return;
    tool.last = sig;
    observe('tool_progress', {turnId: tool.turnId, nativeId: id, fields: {version: String(++tool.v)}});
  });
  const finishTool = (id: string, isError?: boolean) => {
    const tool = toolsInFlight.get(id);
    if (!tool) return;
    if (typeof isError === 'boolean') tool.outcome = isError ? 'error' : 'ok';
    if (!tool.outcome || tool.ending) return;
    // Keep the native result until Core acknowledges the call's original identity.
    tool.ending = (async () => {
      await tool.started;
      if (toolsInFlight.get(id) !== tool) return;
      const ack = await observe('tool_end', {turnId: tool.turnId, nativeId: id, fields: {outcome: tool.outcome}});
      if (ack?.ok && toolsInFlight.get(id) === tool) toolsInFlight.delete(id);
    })().finally(() => { tool.ending = undefined; });
  };
  on('tool_execution_end', (event: any) => {
    finishTool(String(event?.toolCallId || ''), Boolean(event?.isError));
  });
  on('message_end', ({message}: any) => {
    // The same finalized result Pi writes to its transcript, without waiting for the turn boundary.
    if (message?.role === 'toolResult') {
      finishTool(String(message.toolCallId || ''), Boolean(message.isError));
    }
    if (message?.role !== 'assistant') return;
    finalMessage = message;
    const at = Number.isFinite(message.timestamp) ? message.timestamp / 1000 : Date.now() / 1000;
    if (message.provider === 'zai-coding-cn' && message.stopReason === 'error'
        && Number.isFinite(message.timestamp) && typeof message.errorMessage === 'string') {
      try {
        const match = /^429:\s*(\{[\s\S]*\})\s*$/.exec(message.errorMessage);
        const error = match && JSON.parse(match[1]);
        if (typeof error?.message !== 'string' || !error.message.includes('使用上限')) return;
        const code = String(error.code);
        const fiveHour = code === '1308' && /\b5\s*小时/.test(error.message);
        if (fiveHour || (code === '1310' && /每周|每月/.test(error.message)))
          observe('quota', {ts:at, fields:{status:429, reason:'quota_exhausted',
            ...(fiveHour ? {limit_window:'five_hour'} : {}),
            act_key:`pi:quota:${currentTurnId || message.timestamp}`}});
      } catch { /* A malformed provider error is not quota evidence. */ }
    } else if (['stop', 'length', 'toolUse'].includes(message.stopReason) && Number.isFinite(message.timestamp)
        && currentTurnId && Array.isArray(message.content) && message.content.length) {
      reported(() => hostClient?.hostEvent('model_progress', at,
        {turn_id:currentTurnId, native_id:`pi:message:${currentTurnId}`}));
    }
  });
  on('agent_end', (event: any) => {
    if (Array.isArray(event?.messages)) finalMessage = event.messages.findLast((m: any) => m?.role === 'assistant');
  });
  // Pi names the stored assistant entry only at turn_end; its usage is the provider's own count.
  const reportUsage = (event: any, ctx: any) => {
    const entryId = String(event?.messageEntryId || '');
    if (!entryId) return;
    const got = ctx?.sessionManager?.getEntry?.(entryId);
    const msg = got?.message ?? got, usage = msg?.usage;
    if (!usage || typeof usage !== 'object') return;
    const count = (v: any) => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? Math.round(v) : undefined);
    const input = count(usage.input);
    const tokens = { in: input === undefined ? undefined : input + (count(usage.cacheWrite) ?? 0),
      out: count(usage.output), cache: count(usage.cacheRead) };
    if (!Object.values(tokens).some(Boolean)) return;
    const entry: any = { entry_id: entryId, tokens };
    const refs = new Set<string>();
    for (const result of Array.isArray(event?.toolResults) ? event.toolResults : []) {
      const key = result?.toolName === "office_work_publish" ? "sub_ref" : result?.toolName === "office_work_review" ? "review_ref" : "";
      const ref = key && result?.isError === false && result.details?.ok !== false && result.details?.[key];
      if (typeof ref === "string" && ref.trim()) refs.add(ref);
    }
    if (refs.size === 1) entry.ref = [...refs][0];
    if (typeof msg.model === 'string' && msg.model) entry.model = msg.model;
    if (typeof msg.timestamp === 'number' && Number.isFinite(msg.timestamp)) entry.at = msg.timestamp / 1000;
    reported(() => wakeLoop?.reportUsage?.([entry], `usage:pi:${entryId}`));
  };
  on('turn_end', async (event: any, ctx: any) => {
    for (const result of event?.toolResults || []) {
      finishTool(String(result?.toolCallId || ''), Boolean(result?.isError));
    }
    // Retried only at Pi's existing boundary, with a completion actually observed.
    for (const id of toolsInFlight.keys()) finishTool(id);
    const closed = wakeLoop?.turnClosed(currentTurnId);
    await observe('turn_end', {turnId:currentTurnId, attemptId:closed?.attempt_id,
      fields:currentTurnId ? {act_key:`pi:turn_end:${currentTurnId}`} : undefined});
    reportUsage(event, ctx);
    if (!ctx.signal?.aborted && event.outcome === 'completed' && event.toolResults?.length && Array.isArray(event.entries)) {
      const draft = await wakeLoop?.insertAtToolBoundary(ctx);
      if (draft) return {entries: [...event.entries, draft], continue: true};
    }
  });
  // Pi's deltas carry no id of their own; the wake loop supplies the attempt they belong to.
  on('message_update', (event: any) => {
    const t = String(event?.assistantMessageEvent?.type || '');
    if (t !== 'text_delta' && t !== 'thinking_delta') return;
    reported(() => wakeLoop?.modelProgress?.({ turnId: currentTurnId }));
  });
  on('before_agent_start', async (event: any, ctx: any) => {
    try { await wakeLoop?.beforeAgentStart?.(event, ctx); } catch { }
  });
  on('turn_start', async (_event: any, ctx: any) => {
    await wakeLoop?.confirmToolBoundary(ctx);
  });
  on('agent_start', async (_event: any, ctx: any) => {
    try { await wakeLoop?.agentStart?.(ctx); } catch { }
  });
  on('agent_settled', async (event: any, ctx: any) => {
    try { await wakeLoop?.agentSettled?.(event, ctx); } catch { }
    if (runId && currentTurnId) {
      const outcome = event?.aborted === true ? 'interrupted' : finalMessage?.stopReason === 'error' ? 'failed'
        : ['stop', 'length'].includes(finalMessage?.stopReason) ? 'completed' : undefined;
      if (outcome || event?.aborted === true) {
        const status = outcome === 'failed' && typeof finalMessage?.errorMessage === 'string'
          ? /^(?:Upstream status )?([1-5]\d\d)\s*:/i.exec(finalMessage.errorMessage)?.[1] : undefined;
        await observe('turn_end', {turnId:currentTurnId, ts:Date.now() / 1000, fields:{act_key:`pi:run_end:${runId}`, ...(outcome ? {outcome} : {}),
          ...(outcome === 'failed' ? {reason:'provider_error'} : {}), ...(status ? {status:Number(status)} : {})}});
      }
      if (outcome && outcome !== 'interrupted' && ctx?.isIdle?.() === true) await observe('session_idle', {nativeId:currentTurnId, ts:Date.now() / 1000,
        fields:{act_key:`pi:idle:${runId}`, process_pid:process.pid}});
    }
  });
  on('session_start', (_e: any, ctx: any) => { startWakeLoop(ctx); });
  on('agent_settled', (_e: any, ctx: any) => { startWakeLoop(ctx); });
  on('session_shutdown', () => { stopWakeLoop(); });

  // Pi snapshots handlers for an event dispatch; handlers added by loadFull during the
  // current session_start cannot receive that same event. Start the already-bound session now.
  if (initialCtx) startWakeLoop(initialCtx);
  };

  // Unbound sessions expose only the shared join request; a verified endpoint enables the full surface.
  let boundUnsubs: Array<() => void> = [];
  const recordingPi = (): any => new Proxy(pi, {
    get(target: any, prop: string | symbol) {
      if (prop === "on") {
        return (event: string, handler: any) => {
          const off = target.on(event, handler);
          if (typeof off === "function") boundUnsubs.push(off);
          return off;
        };
      }
      const value = target[prop];
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
  // A session switch starts a new generation, so work still waiting for the old one changes nothing.
  let surfaceGen = 0;
  let fullLoaded = false;
  const session = (ctx: any) => ({
    ref: String(ctx?.sessionManager?.getSessionId?.() || ''), session_ref: sessionRefOf(ctx),
  });
  const joinOptions = {scope: 'join' as const, home, session};
  const loadFull = (ctx: any, gen: number) => {
    if (fullLoaded || gen !== surfaceGen) return;
    keepDeliveredEndpoint(null, ctx);
    fullLoaded = true;
    try {
      const via = recordingPi();
      officePiTools(via, {scope: 'full', home, session});
      wireBoundFeatures(via, ctx);
    } catch { fullLoaded = false; }
  };
  const unloadFull = () => {
    fullLoaded = false;
    const offs = boundUnsubs; boundUnsubs = [];
    for (const off of offs) { try { off(); } catch { } }
    // Only this extension's tools go; the join request stays, and other tools are the user's.
    try {
      pi.setActiveTools(pi.getActiveTools().filter((n: string) =>
        n === 'office_request_create' || !TOOL_NAMES.includes(String(n))));
    } catch { }
    officePiTools(pi, joinOptions);
  };
  officePiTools(pi, joinOptions);
  const attachAtSafePoint = async (ctx: any) => {
    const gen = surfaceGen;
    if (!fullLoaded && await prepareSessionEndpoint(ctx, "", gen) && gen === surfaceGen) loadFull(ctx, gen);
  };
  pi.on("before_agent_start", async (_event: any, ctx: any) => { await attachAtSafePoint(ctx); });
  const connectText = TOOL_TEXT._office_connect;
  pi.registerCommand("office-connect", {
    description: connectText.description,
    handler: async (args: string, ctx: any) => {
      const selected = args.trim();
      if (!selected) { ctx.ui.notify(connectText.usage, "warning"); return; }
      if (fullLoaded && resolve(selected) !== resolve(process.env.OFFICE_ENDPOINT_FILE || "")) {
        ctx.ui.notify(connectText.already_connected, "error"); return;
      }
      const gen = surfaceGen;
      try {
        if (!await prepareSessionEndpoint(ctx, selected, gen) || gen !== surfaceGen) {
          ctx.ui.notify(connectText.wrong_endpoint, "error"); return;
        }
        loadFull(ctx, gen);
        ctx.ui.notify(fullLoaded ? connectText.connected : connectText.tools_failed, fullLoaded ? "info" : "error");
      } catch { ctx.ui.notify(connectText.unavailable, "error"); }
    },
  });
  // Only a switch that happened raises session_start; session_before_switch can still be cancelled.
  pi.on("session_start", async (_event: any, ctx: any) => {
    surfaceGen += 1; const gen = surfaceGen;
    try { await prepareSessionEndpoint(ctx, "", gen); } catch { /* keep the session unbound */ }
    if (gen !== surfaceGen) return;
    if (boxForSession(ctx)) loadFull(ctx, gen);
    else unloadFull();
  });
  pi.on("tool_result", async (event: any, ctx: any) => {
    if (event?.toolName === "office_request_create" && !event.isError) await attachAtSafePoint(ctx);
  });
}
