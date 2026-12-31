#!/usr/bin/env node
// Antigravity CLI (agy acp) native-session adapter for BOXZ OFFICE.
// Core remains the sole owner of selection, authorization, durable delivery, and settlement.
import { createHash, randomUUID } from "node:crypto";
import { existsSync, openSync, readFileSync, readSync, fstatSync, watch, closeSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { openNativeEndpoint, sameEndpoint } from "./office_socket.mjs";
import { createRoundClient, isTransient, releaseVersion } from "./office_round.mjs";
import { createWakeLoop, writeReceiptStore } from "./office_wake_loop.mjs";
import { hostError, httpStatus, receiptRef, reportSkill, usageEntry } from "./office_host.mjs";

export const AGY_SESSION_RE = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const sha256Text = (text) => createHash("sha256").update(text, "utf8").digest("hex");
const eventSeconds = () => (performance.timeOrigin + performance.now()) / 1000;

export function agyTranscriptPath(sessionId, { home, geminiDir, appDataDir } = {}) {
	if (typeof sessionId !== "string" || !AGY_SESSION_RE.test(sessionId)) return "";
	const userHome = home || process.env.HOME || homedir();
	const gem = geminiDir || ".gemini";
	const gemBase = isAbsolute(gem) ? gem : join(userHome, gem);
	const appDir = appDataDir || "antigravity-cli";
	return join(gemBase, appDir, "brain", sessionId, ".system_generated", "logs", "transcript.jsonl");
}

export function extractUserRequest(content) {
	if (typeof content !== "string") return "";
	const tag = "<USER_REQUEST>\n";
	const start = content.indexOf(tag);
	if (start < 0) return content;
	const bodyStart = start + tag.length;
	const end = content.indexOf("\n</USER_REQUEST>", bodyStart);
	return end < 0 ? "" : content.slice(bodyStart, end);
}

function transcriptIndex(session) {
	let fd;
	try { fd = openSync(session.transcriptPath, "r"); } catch { return null; }
	try {
		const file = fstatSync(fd);
		const key = `${file.dev}:${file.ino}`;
		let index = session.transcriptIndex;
		if (!index || index.key !== key || file.size < index.offset) {
			index = session.transcriptIndex = { key, offset: 0, partial: Buffer.alloc(0), step: -1, answer: "", inputs: new Map() };
		}
		const wanted = new Set([...Object.values(session.attached?.store.submissions || {}),
			...session.clientPrompts.values()].map((s) => s.textSha256).filter(Boolean));
		for (const hash of index.inputs.keys()) if (!wanted.has(hash)) index.inputs.delete(hash);
		const chunk = Buffer.alloc(Math.min(file.size - index.offset, 64 * 1024));
		while (index.offset < file.size) {
			const n = readSync(fd, chunk, 0, Math.min(chunk.length, file.size - index.offset), index.offset);
			if (!n) break;
			index.offset += n;
			let bytes = Buffer.concat([index.partial, chunk.subarray(0, n)]);
			while (true) {
				const end = bytes.indexOf(10);
				if (end < 0) break;
				const line = bytes.subarray(0, end);
				bytes = bytes.subarray(end + 1);
				let event;
				try { event = JSON.parse(line.toString("utf8")); } catch { continue; }
				if (!Number.isInteger(event?.step_index)) continue;
				index.step = Math.max(index.step, event.step_index);
				if (event.type === "CHECKPOINT") index.compacted = Date.parse(event.created_at) / 1000;
				if (event.type === "PLANNER_RESPONSE") index.answer = String(event.content ?? "").trim().slice(0, 100);
				if (event.type !== "USER_INPUT") continue;
				const hash = sha256Text(extractUserRequest(event.content));
				if (!wanted.has(hash)) continue;
				const steps = index.inputs.get(hash) || [];
				steps.push(event.step_index);
				index.inputs.set(hash, steps);
			}
			index.partial = bytes;
		}
		return index;
	} catch { return null; }
	finally { closeSync(fd); }
}

function inputStep(index, hash, baseline) {
	const steps = index?.inputs.get(hash)?.filter((step) => step > baseline) || [];
	return steps.length === 1 ? steps[0] : undefined;
}

function processEnded(pid) {
	if (!Number.isSafeInteger(pid) || pid <= 0) return false;
	try { process.kill(pid, 0); }
	catch (error) { return error.code === "ESRCH"; }
	return false;
}

export function turnOutcome(rpcResponse) {
	if (rpcResponse?.error) {
		const { message, status, data } = rpcResponse.error;
		return { outcome: "failed", aborted: true, ...httpStatus(data?.status ?? status),
			...hostError(data?.reason ?? data?.status, message || "ACP prompt error") };
	}
	const stopReason = rpcResponse?.result?.stopReason;
	if (stopReason === "cancelled") return { outcome: "cancelled", aborted: true };
	if (stopReason === "end_turn") return { outcome: "completed", aborted: false };
	return { outcome: "interrupted", aborted: true };
}

export function injectOfficeMcp(mcpServers, { home, nodePath = process.execPath, mcpServerPath, name = "office", sessionId } = {}) {
	const list = Array.isArray(mcpServers) ? mcpServers.slice() : [];
	if (!home || !mcpServerPath) return list;
	if (list.some((item) => item && typeof item === "object" && item.name === name)) return list;
	list.push({ name, command: nodePath, args: [mcpServerPath, "--agy-native", "--home", home],
		env: sessionId ? [{ name: "OFFICE_STARTUP_SESSION", value: sessionId }] : [] });
	return list;
}

/** The tool that ran. AGY reaches some through its own `call_mcp_tool`, which names the real one in its arguments. */
const toolName = (update) => String((update?.name === "call_mcp_tool" && update.rawInput?.ToolName) || update?.name || update?.title || "");

function parseWorkReceiptRef(update) {
	if (update?.status === "failed" || update?.status === "error") return "";
	const candidates = [];
	if (typeof update?.rawOutput === "string") candidates.push(update.rawOutput);
	if (Array.isArray(update?.content)) {
		for (const item of update.content) {
			const text = item?.content?.text ?? item?.text;
			if (typeof text === "string") candidates.push(text);
		}
	}
	return candidates.map((text) => receiptRef(toolName(update), text)).find(Boolean) ?? "";
}

function readReceiptStore(path) {
	try {
		const data = JSON.parse(readFileSync(path, "utf8"));
		if (data && typeof data === "object") {
			return {
				receipts: data.receipts && typeof data.receipts === "object" ? data.receipts : {},
				submissions: data.submissions && typeof data.submissions === "object" ? data.submissions : {},
				baselines: data.baselines && typeof data.baselines === "object" ? data.baselines : {},
				monitor: data.monitor,
			};
		}
	} catch { /* missing or unreadable store starts empty */ }
	return { receipts: {}, submissions: {}, baselines: {} };
}

/**
 * Core AGY ACP session coordinator.
 *
 * Bridges any ACP JSON-RPC transport to BOXZ OFFICE:
 *   - injects the native `office` MCP server on session open (no global config writes)
 *   - attaches to `<home>/sock/agy-<sessionId>.endpoint.json` when registered
 *   - verifies 3 stages separately: submitted (`before_enqueue`), host-received (`transcript.jsonl`
 *     `USER_INPUT`), and terminal settlement (exact `session/prompt` response or native process exit)
 *   - reconciles lost replies and restarts along the original batch without duplicate triggers
 */
export function createAgyAdapter({
	home,
	acpSend,
	acpPid = () => process.pid,
	transcriptHome,
	geminiDir = ".gemini",
	appDataDir = "antigravity-cli",
	mcpServerPath = join(dirname(fileURLToPath(import.meta.url)), "office-mcp-server.mjs"),
	nodePath = process.execPath,
	officeServerName = "office",
	diag = () => {},
	diagFailure = (msg) => console.error("Office AGY:", msg),
	tuning,
} = {}) {
	if (!home) throw new Error("Office home must be explicit");
	const officeHome = resolve(home);
	const version = releaseVersion(import.meta.url)?.version ?? null;
	const sessions = new Map();
	const internalPrompts = new Map();
	let nextOfficeRpc = 1;
	let nextPromptOrder = 0;
	let sockWatcher = null;
	let closed = false;

	function syncSockWatcher() {
		// Attached sessions are watched too: their endpoint descriptor can be replaced by a
		// higher generation after the native window re-joins. Closing the watcher on attach
		// would leave that session stuck on the old binding forever.
		const need = !closed && [...sessions.values()].some((s) => !s.closing && !s.closed);
		if (!need) { sockWatcher?.close(); sockWatcher = null; return; }
		if (sockWatcher) return;
		const sockDir = join(officeHome, "sock");
		if (!existsSync(sockDir)) return;
		try {
			sockWatcher = watch(sockDir, { persistent: false }, (_event, filename) => {
				if (typeof filename === "string" && !filename.endsWith(".endpoint.json")) return;
				for (const session of sessions.values()) {
					if (session.closing || session.closed) continue;
					if (!session.attached) attach(session.id);
					else maybeReattach(session.id);
				}
				syncSockWatcher();
			});
			sockWatcher.on("error", () => { sockWatcher?.close(); sockWatcher = null; });
		} catch { /* directory unavailable */ }
	}

	function registerSession(sessionId, model = "") {
		if (closed || !AGY_SESSION_RE.test(String(sessionId || ""))) return null;
		let session = sessions.get(sessionId);
		if (session?.closing) {
			void session.chain.then(() => registerSession(sessionId, model));
			return null;
		}
		if (!session) {
			session = {
				id: sessionId,
				model: typeof model === "string" ? model : "",
				transcriptPath: agyTranscriptPath(sessionId, { home: transcriptHome, geminiDir, appDataDir }),
				attached: null,
				closing: false,
				closed: false,
				clientPrompts: new Map(),
				officePrompts: [],
				completedTurn: "",
				transcriptWatcher: null,
				reattachQueued: false,
				chain: Promise.resolve(),
			};
			sessions.set(sessionId, session);
		} else if (model) {
			session.model = model;
		}
		attach(sessionId);
		syncSockWatcher();
		return session;
	}

	function stopTranscriptWatch(session) {
		if (session.transcriptWatcher) {
			session.transcriptWatcher.close();
			session.transcriptWatcher = null;
			session.transcriptWatchTarget = "";
		}
	}

	function ensureTranscriptWatch(session) {
		const active = activePrompt(session);
		if (session.closing || session.closed || !session.attached || !active?.textSha256 || active.started) {
			stopTranscriptWatch(session);
			return;
		}
		if (!session.transcriptPath) return;
		const logsDir = dirname(session.transcriptPath);
		let target = logsDir;
		for (let i = 0; i < 4 && !existsSync(target); i += 1) target = dirname(target);
		if (!existsSync(target)) return;
		if (session.transcriptWatcher && session.transcriptWatchTarget === target) return;
		stopTranscriptWatch(session);
		try {
			session.transcriptWatchTarget = target;
			session.transcriptWatcher = watch(target, { persistent: false }, () => {
				if (target !== logsDir && existsSync(logsDir)) ensureTranscriptWatch(session);
				queueTranscriptCheck(session);
			});
			session.transcriptWatcher.on("error", () => stopTranscriptWatch(session));
		} catch { /* will still confirm on session/update and prompt reply */ }
	}

	function enqueue(session, fn) {
		session.chain = session.chain.then(fn).catch((err) => diagFailure(`session ${session.id}: ${err?.message || err}`));
		return session.chain;
	}

	function queueTranscriptCheck(session) {
		if (session.checkQueued || session.closing || session.closed) return;
		session.checkQueued = true;
		enqueue(session, async () => {
			try { await confirmPendingTranscripts(session); }
			finally { session.checkQueued = false; }
		});
	}

	/**
	 * AGY's own words, when the last thing shown did not come from the model. With no allowance left it ends the
	 * turn normally and puts its notice where the answer would be; only the transcript tells the two apart.
	 */
	function hostNotice(session, said) {
		const answer = said?.trim() ? transcriptIndex(session)?.answer : undefined;
		return answer !== undefined && !(answer && said.includes(answer)) ? said : "";
	}

	function activePrompt(session) {
		const office = session.officePrompts.find((entry) => !entry.ended);
		const client = session.clientPrompts.values().next().value;
		return !client || (office && office.order < client.order) ? office : client;
	}

	async function confirmPendingTranscripts(session, item = activePrompt(session)) {
		const att = session.attached;
		if (!att || session.closed || !item?.textSha256 || item.started) return;
		const index = transcriptIndex(session);
		if ((item.transcriptKey && item.transcriptKey !== index?.key)
			|| inputStep(index, item.textSha256, item.baselineStep) === undefined) return;
		item.model ??= session.model;
		await observeTurnStart(session, item.turnId, item.startedAt ?? eventSeconds());
		if (item.nativeId) await att.loop.agentStart({});
		item.started = true;
		ensureTranscriptWatch(session);
	}

	async function reportIdleIfReady(session) {
		const att = session.attached;
		if (!att || session.closing || session.closed || !session.completedTurn) return;
		if (session.clientPrompts.size > 0 || session.officePrompts.length > 0) return;
		const turn = session.completedTurn;
		session.completedTurn = "";
		await att.loop.reportMonitor(["session_idle", eventSeconds(), {
			native_id: turn, process_pid: acpPid(), act_key: `agy:idle:${turn}`,
		}]);
	}

	function persistMonitor(att) {
		try { writeReceiptStore(att.receiptFile, att.store); return true; }
		catch (error) { diagFailure(`cannot persist ACP monitoring events: ${error.message}`); return false; }
	}

	async function observeTurnStart(session, turnId, at) {
		const att = session.attached;
		if (!att || session.closed) return;
		session.completedTurn = "";
		await att.loop.reportMonitor(["turn_start", at, {
			turn_id: turnId, process_pid: acpPid(), act_key: `agy:turn_start:${turnId}`,
		}]);
	}

	async function observeTurnEnd(session, entry, rpcResponse, out, at) {
		const att = session.attached;
		if (!att || session.closed) return;
		const { turnId, refs } = entry;
		const { aborted, ...end } = out;
		await att.loop.reportMonitor(["turn_end", at, { turn_id: turnId, ...end, act_key: `agy:turn_end:${turnId}` }]);
		const compacted = transcriptIndex(session)?.compacted;
		if (compacted && compacted !== session.compacted) {
			session.compacted = compacted;
			await att.loop.reportMonitor(["compacted", compacted, { act_key: `agy:compacted:${session.id}:${compacted}` }]);
		}
		session.completedTurn = out.outcome === "completed" ? turnId : "";
		const counts = rpcResponse?.result?.usage;
		const usage = usageEntry({ id: turnId, at: Date.now() / 1000, model: entry.model ?? session.model, refs,
			input: counts?.inputTokens, output: counts?.outputTokens, cache: counts?.cachedReadTokens });
		if (usage) await att.loop.reportUsage([usage], `usage:agy:${turnId}`);
	}

	async function recoveryEntries(session, att) {
		const { endpoint, client, store } = att;
		const live = new Set(session.officePrompts.map((item) => item.nativeId));
		const savedByNative = new Map(Object.values(store.receipts).map((r) => [r.harnessRef, r]));
		const nativeIds = new Set([...savedByNative.keys(), ...Object.keys(store.submissions)]);
		const entries = [];
		let retrySoon = false, pending = false;
		let index;
		for (const nativeId of nativeIds) {
			if (!nativeId || live.has(nativeId)) continue;
			const saved = savedByNative.get(nativeId);
			const sub = store.submissions[nativeId];
			const end = saved?.end || sub?.end || (processEnded(sub?.pid) ? { type: "agent_settled", aborted: true } : null);
			if (!end) { pending = true; continue; }
			if (saved) {
				entries.push({ type: "custom", customType: "office.receipt", data: { ...saved, end } });
				continue;
			}
			// USER_INPUT proves receipt only. A planner step is never a terminal.
			if (index === undefined) index = transcriptIndex(session);
			if ((sub.transcriptKey && sub.transcriptKey !== index?.key)
				|| inputStep(index, sub.textSha256, sub.baselineStep ?? -1) === undefined) {
				pending = true;
				continue;
			}
			const prior = await client.roundState(undefined, sub.token, sub.token ? undefined : nativeId);
			const payload = prior?.payloads?.find((p) => p.payload_sha256 === sub.textSha256
				&& typeof p.text === "string" && sha256Text(p.text) === sub.textSha256);
			if (!prior?.token || !payload) {
				if (prior?.reason_code === "unit_not_carried" || prior?.code === "not_found") continue;
				pending = true;
				retrySoon ||= isTransient(prior);
				continue;
			}
			entries.push({ type: "custom", customType: "office.receipt", data: {
				unit: prior.box, token: prior.token, anchorRef: payload.ref, attemptKey: payload.attempt_key,
				batchSha256: sub.textSha256, sessionFile: session.id, harnessRef: nativeId,
				actor: endpoint.actor, bindingId: endpoint.bindingId, generation: endpoint.generation,
				instance: endpoint.instance, end,
			} });
		}
		return { entries, pending, retrySoon };
	}

	function attach(sessionId) {
		const session = sessions.get(sessionId);
		if (!session || session.closing || session.closed || session.attached) return Boolean(session?.attached);
		const endpoint = openNativeEndpoint(officeHome, "agy", sessionId);
		if (!endpoint.ok) return false;
		const client = createRoundClient({ socketPath: endpoint.socketPath, tokenFile: endpoint.tokenFile });
		const receiptFile = join(officeHome, endpoint.endpoint.actor, `.agy-receipts-${sessionId}.json`);
		const store = readReceiptStore(receiptFile);
		const { generation, instance } = endpoint.endpoint;
		if (store.monitor?.generation !== generation || store.monitor?.instance !== instance || !Array.isArray(store.monitor.events))
			store.monitor = { generation, instance, events: [] };
		const att = { endpoint: endpoint.endpoint, client, receiptFile, store };
		const isCurrent = () => !closed && !session.closing && !session.closed && session.attached?.client === client;
		const host = {
			sessionRef: () => sessionId,
			instanceId: () => `agy:${endpoint.endpoint.instance}@${sessionId}`,
			acceptWhileBusy: true,
			conditionalOwner: true,
			restoreAdmission: true,
			monitor: { binding: [endpoint.endpoint.bindingId, generation, instance],
				events: store.monitor.events, save: () => persistMonitor(att) },
			beforeBegin: () => {
				if (!isCurrent()) throw new Error("AGY session unavailable");
			},
			receiptEntries: () => recoveryEntries(session, att),
			receiptFromCore: true,
			saveReceipt: async (receipt) => {
				if (session.closed && receipt.done && receipt.end) return;
				if (receipt.done) {
					delete store.receipts[receipt.token];
					delete store.submissions[receipt.harnessRef];
					delete store.baselines[receipt.harnessRef];
				} else {
					store.receipts[receipt.token] = JSON.parse(JSON.stringify(receipt));
				}
				writeReceiptStore(receiptFile, store);
			},
			triggerTurn: async (text, details) => {
				if (!isCurrent()) throw Object.assign(new Error("AGY session unavailable"), { notSent: true });
				const index = transcriptIndex(session);
				const nativeId = randomUUID();
				if (!await loop.submittedExact(text, {}, nativeId)) {
					throw Object.assign(new Error("admission refused"), { notSent: true });
				}
				if (!isCurrent()) throw Object.assign(new Error("AGY session unavailable"), { notSent: true });
				const submission = { nativeId, token: details.officeRoundToken, baselineStep: index?.step ?? -1,
					transcriptKey: index?.key, textSha256: sha256Text(text), pid: acpPid() };
				store.submissions[nativeId] = submission;
				try { writeReceiptStore(receiptFile, store); }
				catch (error) {
					delete store.submissions[nativeId];
					throw Object.assign(error, { notSent: true });
				}
				const rpcId = `office:agy:${nextOfficeRpc++}`;
				const turnId = `${sessionId}:office:${randomUUID()}`;
				const promptEntry = {
					...submission, rpcId, turnId, order: nextPromptOrder++,
					started: false, ended: false, refs: new Set(),
				};
				session.officePrompts.push(promptEntry);
				internalPrompts.set(rpcId, { session, entry: promptEntry });
				ensureTranscriptWatch(session);
				try {
					acpSend({
						jsonrpc: "2.0",
						id: rpcId,
						method: "session/prompt",
						params: { sessionId, prompt: [{ type: "text", text }] },
					});
				} catch (error) {
					internalPrompts.delete(rpcId);
					const idx = session.officePrompts.indexOf(promptEntry);
					if (idx >= 0) session.officePrompts.splice(idx, 1);
					stopTranscriptWatch(session);
					throw error;
				}
				queueTranscriptCheck(session);
			},
		};
		const loop = createWakeLoop({ client, box: endpoint.endpoint.actor, host, diag, diagFailure, tuning });
		att.loop = loop;
		session.attached = att;
		enqueue(session, () => client.hostEvent("loaded", Date.now() / 1000, { version }));
		void loop.start({});
		syncSockWatcher();
		return true;
	}

	/**
	 * A native window that re-joins writes a descriptor with the same `agy-<sessionId>`
	 * binding and a higher generation. Rebind only at a safe point: no Office prompt and no
	 * client prompt is in flight. The old loop is stopped and detached; the new attach builds
	 * a fresh monitor store for the new generation. Old receipts/events are never relabelled.
	 */
	function maybeReattach(sessionId) {
		const session = sessions.get(sessionId);
		if (!session || session.reattachQueued || session.closing || session.closed || !session.attached)
			return Promise.resolve(false);
		session.reattachQueued = true;
		return enqueue(session, async () => {
			try {
				if (session.closing || session.closed || !session.attached) return false;
				if (session.clientPrompts.size > 0 || session.officePrompts.length > 0) return false;
				const next = openNativeEndpoint(officeHome, "agy", sessionId);
				if (!next.ok) return false;
				if (sameEndpoint(session.attached.endpoint, next.endpoint)) return false;
				const att = session.attached;
				att.loop.stop();
				session.attached = null;
				return attach(sessionId);
			} finally {
				session.reattachQueued = false;
			}
		});
	}

	function detach(sessionId) {
		const session = sessions.get(sessionId);
		if (!session || session.closing || session.closed) return session?.chain || Promise.resolve();
		session.closing = true;
		stopTranscriptWatch(session);
		syncSockWatcher();
		const at = eventSeconds();
		return enqueue(session, async () => {
			session.closed = true;
			sessions.delete(sessionId);
			for (const [rpcId, item] of internalPrompts) {
				if (item.session === session) internalPrompts.delete(rpcId);
			}
			const att = session.attached;
			if (!att) return;
			try {
				await att.loop.reportMonitor(["session_end", at, { act_key: `agy:session_end:${sessionId}:${at}` }]);
			} finally {
				att.loop.stop();
				session.attached = null;
			}
		});
	}

	function handleClientRequest(msg) {
		if (!msg || typeof msg !== "object" || typeof msg.method !== "string") return msg;
		const { method, params } = msg;
		if (method === "session/new" || method === "session/load" || method === "session/resume") {
			const nextParams = { ...(params || {}), mcpServers: injectOfficeMcp(params?.mcpServers, {
				home: officeHome, nodePath, mcpServerPath, name: officeServerName, sessionId: params?.sessionId }) };
			return { ...msg, params: nextParams };
		}
		if (method === "session/prompt" && typeof params?.sessionId === "string" && msg.id !== undefined) {
			const session = registerSession(params.sessionId);
			if (session) {
				// Queue the safe-point check now; if this prompt is already starting, the check
				// sees a busy session and does nothing. `completePrompt` checks again afterwards.
				maybeReattach(session.id);
				const turnId = `${session.id}:client:${randomUUID()}`;
				const piece = params.prompt?.length === 1 ? params.prompt[0] : null;
				const textSha256 = typeof piece?.text === "string" && piece.type === "text" && sha256Text(piece.text);
				const index = session.attached && textSha256 ? transcriptIndex(session) : null;
				const track = { turnId, order: nextPromptOrder++, started: false, refs: new Set(),
					textSha256, baselineStep: index?.step ?? -1, transcriptKey: index?.key };
				session.clientPrompts.set(msg.id, track);
				ensureTranscriptWatch(session);
			}
		}
		return msg;
	}

	async function completePrompt(session, entry, msg, at) {
		const att = session.attached;
		if (!att || session.closed) return;
		const out = turnOutcome(msg);
		const notice = out.outcome === "completed" && hostNotice(session, entry.last?.text);
		// AGY counts every model call that answered. The transcript may lag; a count proves the words are the model's.
		if (notice && !entry.last.counted) {
			out.error = notice;
			// A step of the turn with no count is a call that failed. AGY's answer to its own command, like /usage, is no step.
			if (entry.last.step) out.outcome = "failed";
		}
		if (entry.nativeId) {
			entry.startedAt ??= at;
			const sub = att.store.submissions[entry.nativeId];
			if (sub) {
				sub.end = { type: "agent_settled", aborted: out.aborted };
				try { writeReceiptStore(att.receiptFile, att.store); }
				catch (error) { diagFailure(`cannot persist ACP terminal: ${error.message}`); }
			}
			await confirmPendingTranscripts(session, entry);
		}
		if (!entry.started && !entry.nativeId && !msg.error && msg.result?.stopReason) {
			await observeTurnStart(session, entry.turnId, at);
			entry.started = true;
		}
		if (entry.started) await observeTurnEnd(session, entry, msg, out, at);
		if (entry.nativeId) {
			att.loop.turnClosed(entry.turnId);
			await att.loop.agentSettled({ nativeId: entry.nativeId, aborted: out.aborted }, {});
			session.officePrompts.splice(session.officePrompts.indexOf(entry), 1);
			if (!entry.started) att.loop.retryReceipts();
		}
		ensureTranscriptWatch(session);
		await reportIdleIfReady(session);
		queueTranscriptCheck(session);
		// The turn is over and the session is idle: this is the safe point for a re-join
		// descriptor that arrived while the old generation was still working.
		maybeReattach(session.id);
	}

	// A command's call stays open until the command ends, even one AGY moved to the background.
	function reportTool(session, turnId, { sessionUpdate, toolCallId, status, kind, name, rawInput }) {
		const ended = status === "completed" || status === "failed";
		if (typeof toolCallId !== "string" || !toolCallId || (!ended && sessionUpdate !== "tool_call")) return;
		const at = eventSeconds();
		enqueue(session, () => void session.attached?.client.hostEvent(ended ? "tool_end" : "tool_start", at, {
			turn_id: turnId, native_id: toolCallId,
			...(ended ? { outcome: status === "completed" ? "ok" : "error" } : { process_pid: acpPid(), tool_name: kind || name }),
		}));
		if (!ended) enqueue(session, () => session.attached
			&& reportSkill(session.attached.client, kind || name, rawInput, at, { turn_id: turnId, native_id: toolCallId }));
	}

	function handleAcpMessage(msg, pendingClientRequests) {
		if (!msg || typeof msg !== "object") return { forward: true, message: msg };
		// Only the response keyed to this ACP invocation can finish that Office batch.
		if (msg.id !== undefined && !msg.method && internalPrompts.has(msg.id)) {
			const { session, entry } = internalPrompts.get(msg.id);
			entry.last = session.last;
			session.last = null;
			internalPrompts.delete(msg.id);
			entry.ended = true;
			const at = eventSeconds();
			enqueue(session, () => completePrompt(session, entry, msg, at));
			return { forward: false };
		}
		if (msg.id !== undefined && !msg.method && pendingClientRequests?.has(msg.id)) {
			const req = pendingClientRequests.get(msg.id);
			if (["session/new", "session/load", "session/resume"].includes(req.method) && !msg.error && msg.result) {
				const sid = msg.result.sessionId ?? (req.method === "session/new" ? undefined : req.params?.sessionId);
				if (req.method === "session/new" || sid === req.params?.sessionId)
					registerSession(sid, msg.result.models?.currentModelId || "");
			} else if (!msg.error && msg.result && (req.method === "session/set_model"
				|| (req.method === "session/set_config_option" && req.params?.configId === "model"))) {
				const session = sessions.get(req.params?.sessionId);
				const model = req.method === "session/set_model" ? req.params?.modelId
					: msg.result.configOptions?.find?.(option => option.id === "model")?.currentValue;
				if (session && typeof model === "string" && model) session.model = model;
			} else if (req.method === "session/close" && typeof req.params?.sessionId === "string" && !msg.error) {
				void detach(req.params.sessionId);
			} else if (req.method === "session/prompt" && typeof req.params?.sessionId === "string") {
				const session = sessions.get(req.params.sessionId);
				const entry = session?.clientPrompts.get(msg.id);
				if (entry) {
					entry.last = session.last;
					session.last = null;
					session.clientPrompts.delete(msg.id);
					const at = eventSeconds();
					enqueue(session, async () => {
						if (!session.attached) attach(session.id);
						await completePrompt(session, entry, msg, at);
					});
				}
			}
			return { forward: true, message: msg };
		}
		if (msg.method === "session/update" && typeof msg.params?.sessionId === "string") {
			const session = sessions.get(msg.params.sessionId);
			const update = msg.params.update || {};
			if (session && !session.closing && !session.closed) {
				const kind = update.sessionUpdate;
				const active = activePrompt(session);
				if (kind === "usage_update" && session.last) session.last.counted = true;
				if ((kind === "tool_call" || kind === "tool_call_update")
					&& !session.attached && toolName(update).includes("office_request_create")) {
					enqueue(session, () => { attach(session.id); });
				}
				if (active && (kind === "agent_message_chunk" || kind === "agent_thought_chunk"
					|| kind === "tool_call" || kind === "tool_call_update")) {
					if (!active.startedAt) {
						active.startedAt = eventSeconds();
						active.model ??= session.model;
						if (active.nativeId) queueTranscriptCheck(session);
						else if (!active.started) {
							active.started = true;
							enqueue(session, () => observeTurnStart(session, active.turnId, active.startedAt));
						}
					}
					const text = kind === "agent_message_chunk" ? update.content?.text : "";
					if (kind === "tool_call") session.last = null;
					if (typeof text === "string" && text) {
						const step = update.messageId;
						if (session.last?.step !== step) session.last = null;
						session.last ??= { step, counted: false, text: "" };
						session.last.text = `${session.last.text}${text}`.slice(0, 2000);
					}
					// Only a thought is surely the model: AGY's own notices arrive as messages.
					if (kind === "agent_thought_chunk" && active.nativeId && active.started)
						void session.attached?.loop.modelProgress({ turnId: active.turnId });
					if (kind === "tool_call" || kind === "tool_call_update") {
						const ref = parseWorkReceiptRef(update);
						if (ref) active.refs.add(ref);
						reportTool(session, active.turnId, update);
					}
				}
			}
		}
		return { forward: true, message: msg };
	}

	async function closeAll() {
		if (closed) return;
		closed = true;
		sockWatcher?.close();
		sockWatcher = null;
		await Promise.allSettled([...sessions.keys()].map((id) => detach(id)));
	}

	return {
		registerSession,
		attach,
		detach,
		handleClientRequest,
		handleAcpMessage,
		closeAll,
		sessions,
		internalPrompts,
	};
}
