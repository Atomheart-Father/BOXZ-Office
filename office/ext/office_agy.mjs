#!/usr/bin/env node
// Antigravity CLI (agy acp) native-session adapter for BOXZ OFFICE.
// Core remains the sole owner of selection, authorization, durable delivery, and settlement.
import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { existsSync, openSync, readFileSync, readSync, fstatSync, watch, closeSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { nativeDescriptor, openControlledEndpoint } from "./office_socket.mjs";
import { createRoundClient, releaseVersion } from "./office_round.mjs";
import { createWakeLoop, writeReceiptStore } from "./office_wake_loop.mjs";

export const AGY_SESSION_RE = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const WORK_RECEIPTS = new Map([["office_work_publish", "sub_ref"], ["office_work_review", "review_ref"]]);
const tokenCount = (n) => Number.isSafeInteger(n) && n >= 0 ? n : undefined;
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
			index = session.transcriptIndex = { key, offset: 0, partial: Buffer.alloc(0), step: -1, inputs: new Map() };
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

function extractHttpStatus(text, rpcError) {
	const direct = rpcError?.data?.status ?? rpcError?.status;
	if (Number.isInteger(direct) && direct >= 100 && direct <= 599) return direct;
	const m = /\b(?:Error|status|HTTP)\s+(\d{3})\b/i.exec(String(text || rpcError?.message || ""));
	if (!m) return undefined;
	const code = Number(m[1]);
	return code >= 100 && code <= 599 ? code : undefined;
}

export function turnOutcome(rpcResponse) {
	if (rpcResponse?.error) {
		const msg = String(rpcResponse.error.message || "ACP prompt error");
		return { outcome: "failed", aborted: true, status: extractHttpStatus(msg, rpcResponse.error), reason: msg };
	}
	const stopReason = rpcResponse?.result?.stopReason;
	if (stopReason === "cancelled") return { outcome: "cancelled", aborted: true };
	if (stopReason === "end_turn") return { outcome: "completed", aborted: false };
	return { outcome: "interrupted", aborted: true, reason: typeof stopReason === "string" ? stopReason : undefined };
}

export function quotaError(rpcResponse) {
	const err = rpcResponse?.error;
	if (!err) return null;
	const status = extractHttpStatus("", err);
	if (status === 402 || /ACCOUNT_QUOTA|PAYMENT_REQUIRED/i.test(String(err.data?.reason || err.data?.status || ""))) {
		return { reason: "quota_exhausted", ...(status ? { status } : {}) };
	}
	return null;
}

export function usageEntryFromTurn({ entryId, usage, model, ref, at = Date.now() / 1000 }) {
	if (!usage || typeof usage !== "object") return null;
	const input = tokenCount(usage.inputTokens);
	const output = tokenCount(usage.outputTokens);
	const tokens = {
		in: input,
		out: output,
		cache: tokenCount(usage.cachedReadTokens),
	};
	if (!Object.values(tokens).some(Boolean)) return null;
	return {
		entry_id: entryId, at, tokens,
		...(typeof model === "string" && model ? { model } : {}),
		...(typeof ref === "string" && ref ? { ref } : {}),
	};
}

export function injectOfficeMcp(mcpServers, { home, nodePath = process.execPath, mcpServerPath, name = "office" } = {}) {
	const list = Array.isArray(mcpServers) ? mcpServers.slice() : [];
	if (!home || !mcpServerPath) return list;
	if (list.some((item) => item && typeof item === "object" && item.name === name)) return list;
	list.push({ name, command: nodePath, args: [mcpServerPath, "--agy-native", "--home", home], env: [] });
	return list;
}

function parseWorkReceiptRef(update) {
	const rawName = String(update?.name || update?.title || "");
	let key = "";
	for (const [tool, field] of WORK_RECEIPTS) {
		if (rawName === tool || rawName.endsWith(`_${tool}`) || rawName.includes(tool)) { key = field; break; }
	}
	if (!key || update?.status === "failed" || update?.status === "error") return "";
	const candidates = [];
	if (typeof update?.rawOutput === "string") candidates.push(update.rawOutput);
	if (Array.isArray(update?.content)) {
		for (const item of update.content) {
			const text = item?.content?.text ?? item?.text;
			if (typeof text === "string") candidates.push(text);
		}
	}
	for (const text of candidates) {
		try {
			const parsed = JSON.parse(text);
			if (typeof parsed?.[key] === "string" && parsed[key].trim()) return parsed[key].trim();
		} catch { /* ignore non-JSON output */ }
	}
	return "";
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
		const quota = quotaError(rpcResponse);
		const events = [];
		if (quota) events.push(["quota", at, {
			...quota, turn_id: turnId, act_key: `agy:quota:${turnId}`,
		}]);
		events.push(["turn_end", at, {
			turn_id: turnId,
			outcome: out.outcome,
			...(out.status ? { status: out.status } : {}),
			act_key: `agy:turn_end:${turnId}`,
		}]);
		await att.loop.reportMonitor(...events);
		session.completedTurn = out.outcome === "completed" ? turnId : "";
		const usage = usageEntryFromTurn({
			entryId: turnId,
			usage: rpcResponse?.result?.usage,
			model: entry.model ?? session.model,
			ref: refs?.size === 1 ? [...refs][0] : undefined,
		});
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
				retrySoon ||= prior?.code === "busy" || prior?.unknown === true;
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
		const file = nativeDescriptor(officeHome, "agy", sessionId);
		const endpoint = openControlledEndpoint({ descriptor: file, envDescriptor: "" });
		if (!endpoint.ok || endpoint.endpoint.hostSessionRef !== sessionId || endpoint.endpoint.bindingId !== `agy-${sessionId}`) {
			return false;
		}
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
				const file = nativeDescriptor(officeHome, "agy", sessionId);
				const next = openControlledEndpoint({ descriptor: file, envDescriptor: "" });
				if (!next.ok || next.endpoint.hostSessionRef !== sessionId
					|| next.endpoint.bindingId !== `agy-${sessionId}`) return false;
				const old = session.attached.endpoint;
				const candidate = next.endpoint;
				// bindingId/hostSessionRef were validated above; a higher generation or a new
				// instance under the same binding is the native window's new endpoint.
				const newer = candidate.generation > old.generation
					|| (candidate.generation === old.generation && candidate.instance !== old.instance);
				if (!newer) return false;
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
				home: officeHome, nodePath, mcpServerPath, name: officeServerName }) };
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
	function reportTool(session, turnId, { sessionUpdate, toolCallId, status, kind, name }) {
		const ended = status === "completed" || status === "failed";
		if (typeof toolCallId !== "string" || !toolCallId || (!ended && sessionUpdate !== "tool_call")) return;
		const at = eventSeconds();
		enqueue(session, () => void session.attached?.client.hostEvent(ended ? "tool_end" : "tool_start", at, {
			turn_id: turnId, native_id: toolCallId,
			...(ended ? { outcome: status === "completed" ? "ok" : "error" } : { process_pid: acpPid(), tool_name: kind || name }),
		}));
	}

	function handleAcpMessage(msg, pendingClientRequests) {
		if (!msg || typeof msg !== "object") return { forward: true, message: msg };
		// Only the response keyed to this ACP invocation can finish that Office batch.
		if (msg.id !== undefined && !msg.method && internalPrompts.has(msg.id)) {
			const { session, entry } = internalPrompts.get(msg.id);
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
				if ((kind === "tool_call" || kind === "tool_call_update")
					&& !session.attached && String(update.name || update.title || "").includes("office_request_create")) {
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
					if (typeof text === "string" && text.trim()) {
						if (active.nativeId && active.started) void session.attached?.loop.modelProgress({ turnId: active.turnId });
					}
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

function parseCliArgs(argv) {
	let home = process.env.POSTOFFICE_HOME || "";
	let agyBin = process.env.OFFICE_AGY_BIN || "agy";
	let appDataDir = "antigravity-cli";
	let geminiDir = ".gemini";
	const agyArgs = [];
	let passthrough = false;
	for (let i = 0; i < argv.length; i += 1) {
		const arg = argv[i];
		if (passthrough) { agyArgs.push(arg); continue; }
		if (arg === "--") { passthrough = true; continue; }
		if (arg === "--home" && i + 1 < argv.length) { home = argv[++i]; continue; }
		if (arg.startsWith("--home=")) { home = arg.slice("--home=".length); continue; }
		if (arg === "--agy" && i + 1 < argv.length) { agyBin = argv[++i]; continue; }
		if (arg.startsWith("--agy=")) { agyBin = arg.slice("--agy=".length); continue; }
		if ((arg === "--app-data-dir" || arg === "--app_data_dir") && i + 1 < argv.length) {
			appDataDir = argv[++i];
			agyArgs.push("--app-data-dir", appDataDir);
			continue;
		}
		if ((arg === "--gemini-dir" || arg === "--gemini_dir") && i + 1 < argv.length) {
			geminiDir = argv[++i];
			agyArgs.push("--gemini-dir", geminiDir);
			continue;
		}
		agyArgs.push(arg);
	}
	return { home, agyBin, appDataDir, geminiDir, agyArgs };
}

export function runAgyProxy(argv = process.argv.slice(2)) {
	const cfg = parseCliArgs(argv);
	if (!cfg.home) {
		process.stderr.write("office_agy: --home DIR (or POSTOFFICE_HOME) is required\n");
		process.exit(2);
	}
	const childArgs = ["acp", "--stdio", ...cfg.agyArgs.filter((a) => a !== "--stdio" && a !== "acp")];
	const child = spawn(cfg.agyBin, childArgs, { stdio: ["pipe", "pipe", "inherit"] });
	const pendingClient = new Map();
	const writeToAcp = (obj) => {
		if (!child.stdin || child.stdin.destroyed) throw new Error("agy acp stdin unavailable");
		child.stdin.write(JSON.stringify(obj) + "\n");
	};
	const writeToClient = (obj) => {
		process.stdout.write(JSON.stringify(obj) + "\n");
	};
	const adapter = createAgyAdapter({
		home: cfg.home,
		acpSend: writeToAcp,
		acpPid: () => child.pid || process.pid,
		geminiDir: cfg.geminiDir,
		appDataDir: cfg.appDataDir,
	});

	let clientBuf = "";
	process.stdin.setEncoding("utf8");
	process.stdin.on("data", (chunk) => {
		clientBuf += chunk;
		let nl;
		while ((nl = clientBuf.indexOf("\n")) >= 0) {
			const line = clientBuf.slice(0, nl).trim();
			clientBuf = clientBuf.slice(nl + 1);
			if (!line) continue;
			let msg;
			try { msg = JSON.parse(line); } catch { continue; }
			const out = adapter.handleClientRequest(msg);
			if (out?.id !== undefined && typeof out.method === "string") pendingClient.set(out.id, out);
			try { writeToAcp(out); } catch (err) {
				if (out?.id !== undefined) writeToClient({ jsonrpc: "2.0", id: out.id, error: { code: -32603, message: String(err?.message || err) } });
			}
		}
	});

	let acpBuf = "";
	child.stdout.setEncoding("utf8");
	child.stdout.on("data", (chunk) => {
		acpBuf += chunk;
		let nl;
		while ((nl = acpBuf.indexOf("\n")) >= 0) {
			const line = acpBuf.slice(0, nl).trim();
			acpBuf = acpBuf.slice(nl + 1);
			if (!line) continue;
			let msg;
			try { msg = JSON.parse(line); } catch { continue; }
			const verdict = adapter.handleAcpMessage(msg, pendingClient);
			if (msg.id !== undefined && !msg.method) pendingClient.delete(msg.id);
			if (verdict.forward) writeToClient(verdict.message);
		}
	});

	let shuttingDown = false;
	function shutdown(code = 0) {
		if (shuttingDown) return;
		shuttingDown = true;
		void adapter.closeAll().finally(() => {
			if (child.exitCode === null && !child.killed) child.kill("SIGTERM");
			process.exit(code);
		});
	}
	process.stdin.on("end", () => shutdown(0));
	process.on("SIGTERM", () => shutdown(0));
	process.on("SIGINT", () => shutdown(0));
	child.on("exit", (code) => shutdown(code ?? 0));
	child.on("error", (err) => {
		process.stderr.write(`office_agy: failed to start ${cfg.agyBin}: ${err.message}\n`);
		shutdown(1);
	});
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
	runAgyProxy();
}
