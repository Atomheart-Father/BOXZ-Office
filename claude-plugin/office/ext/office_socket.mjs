// Node-side transport for the frozen endpoint protocol (ENDPOINT_PROTOCOL.md, R package).
//
// Framing   : UTF-8 JSON, one per line, request/response in order on one connection.
// Success   : {"ok": true,  "result": {...}}
// Refusal   : {"ok": false, "code": "<CoreError.code>", "message": "..."}
// Three states, and the fact the exit code needs: every failure says whether a frame was actually
// written on this connection (`sent`). "Nothing went out" (3, unavailable) and "may have been
// applied" (4, unknown) are different answers; a transport that cannot tell them apart forces the
// caller to guess, and guessing here means either a lost letter or a duplicate one.
// Identity  : NEVER written to the wire. The listener fixed trusted_ctx for the socket the
//             connection arrived on. We therefore drop the second argument on purpose: this
//             transport must not become a way to assert identity from the client side.
//
// One connection is reused for sequential calls (the protocol allows it); a concurrent burst
// gets its own connection so responses can never interleave out of order.

import net from "node:net";
import { createHash, randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";
import { existsSync, lstatSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { normLocale } from "./office_tool_spec.mjs";

const REPLY_TIMEOUT_MS = 15000;
// Resource operations really can take 16–20s on a cold scan/apply, and a shared tool is waited for up to 45s.
// Give only those a longer wire budget; every ordinary request still fails fast at 15s.
const SLOW_REPLY_TIMEOUT_MS = 65000;
const SLOW_REPLY_OPS = new Set(["resource.visibility", "resource.mcp_scan", "shared_tool.call", "shared_tool.register", "shared_tool.list"]);
const MAX_REPLY_BYTES = 8 * 1024 * 1024;
const replyDecoder = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true});
const isRecord = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const positiveMs = (value) => {
	const n = Number(value);
	return Number.isFinite(n) && n > 0 ? n : undefined;
};

export function createOfficeSocket({ socketPath, tokenFile, timeouts } = {}) {
	const replyTimeoutMs = positiveMs(timeouts?.replyMs) ?? REPLY_TIMEOUT_MS;
	const slowReplyTimeoutMs = positiveMs(timeouts?.slowReplyMs) ?? SLOW_REPLY_TIMEOUT_MS;
	let tokenPath = typeof tokenFile === "string" && tokenFile ? tokenFile : "";
	// One pooled connection for sequential calls.
	let pooled = null;
	let pending = 0;
	let leased = false;
	let leaseSocket = null;
	let runSocket = null, runQueue = Promise.resolve(), generation = 0, finalClosed = false;
	let authenticatedToken = null;
	const transient = new Set();

	async function exchange(request) {
		if (finalClosed) return {ok:false, error:"socket_closed", message:"controlled client closed", sent:false};
		if (!socketPath) {
			return { ok: false, error: "no_socket_path", message: "No Office socket; nothing was sent.", sent: false };
		}
		if (process.env.OFFICE_TEST_ROOT) {
			try {
				const root = realpathSync(process.env.OFFICE_TEST_ROOT);
				for (const path of [socketPath, tokenPath].filter(Boolean)) {
					// Bun on macOS cannot realpath an actual Unix socket, nor anyone one that is gone. Resolve its parents; leaf symlinks still use realpath.
					const leaf = lstatSync(path, { throwIfNoEntry: false });
					const actual = !leaf || leaf.isSocket() ? join(realpathSync(dirname(path)), basename(path)) : realpathSync(path);
					const location = relative(root, actual);
					if (isAbsolute(location) || location === ".." || location.startsWith(`..${sep}`))
						throw new Error("test endpoint outside OFFICE_TEST_ROOT");
				}
			} catch (error) {
				return {ok: false, error: "endpoint_untrusted", message: error.message, sent: false};
			}
		}
		// Exclusive use: never let two replies interleave on one connection.
		if (leased && (pending || !leaseSocket || leaseSocket.destroyed || pooled !== leaseSocket))
			return {ok:false, error:"socket_closed", message:"controlled connection lost", sent:false};
		if (!leased && request.op === "round.run.begin") {
			const current = generation;
			const next = runQueue.then(() => {
				if (current !== generation) return {ok:false, error:"socket_closed", sent:false};
				if (!runSocket || runSocket.destroyed) { runSocket = new net.Socket(); runSocket.unref(); }
				return rawOn(runSocket, request);
			});
			runQueue = next.then(() => {}, () => {});
			return await next;
		}
		if (pending > 0) {
			const sock = new net.Socket(); transient.add(sock);
			try { return await rawOn(sock, request); } finally { transient.delete(sock); sock.destroy(); }
		}
		pending += 1;
		try {
			if (!pooled || pooled.destroyed) {
				pooled = new net.Socket();
				// Do not let the pooled socket pin the event loop. Without this, a one-shot run
				// (`pi -p`, or an RPC session finishing) stays alive after the last reply and is
				// killed at timeout instead of exiting. Real Pi find: a run with no socket exited
				// instantly; a run that used an office tool hung. An interactive window is
				// unaffected either way, so this only removes the hang.
				pooled.unref();
			}
			return await rawOn(pooled, request);
		} finally {
			pending -= 1;
		}
	}

	function rawOn(sock, request) {
		return new Promise((resolve) => {
			const chunks = [];
			let bytes = 0;
			let wrote = false;
			const done = (v) => {
				clearTimeout(timer);
				sock.off("data", onData);
				sock.off("error", onErr);
				sock.off("close", onClose);
				resolve(v);
			};
			const invalidReply = () => {
				done({ ok: false, error: "outcome_unknown", message: "endpoint sent an invalid reply", sent: wrote });
				sock.destroy();
			};
			const onData = (chunk) => {
				const nl = chunk.indexOf(10);
				const part = nl < 0 ? chunk : chunk.subarray(0, nl);
				bytes += part.length;
				if (bytes > MAX_REPLY_BYTES) return invalidReply();
				chunks.push(part);
				if (nl < 0) return;
				let parsed;
				try {
					parsed = JSON.parse(replyDecoder.decode(Buffer.concat(chunks, bytes)));
				} catch {
					return invalidReply();
				}
				if (!isRecord(parsed)) return invalidReply();
				// Success -> hand the result up as-is, matching Core's method return shape.
				// Refusal -> same {ok,error,message} envelope the rest of my layer expects.
				if (parsed.ok === false && typeof parsed.code === "string" && parsed.code.trim()
					&& (parsed.message === undefined || typeof parsed.message === "string")) {
					// Carry Core's own machine-readable reason through untouched. It is the field the
					// endpoint put on the wire (endpoint.py forwards CoreError.detail["reason_code"]);
					// nothing here reads the human message, and nothing is invented when it is absent.
					const out = { ok: false, error: parsed.code, message: parsed.message };
					if (typeof parsed.message_en === "string") out.message_en = parsed.message_en;
					if (parsed.code === 'unauthorized_attempt' && authenticatedToken && frame.session_token !== authenticatedToken)
						out.credential_changed = true;
					if (typeof parsed.reason_code === "string" && parsed.reason_code) {
						out.reason_code = parsed.reason_code;
					}
					// I-24: carry `detail` too. R-9 put a whitelisted slice of Core's refusal detail on
					// the wire (work_ref/sub_ref/current_kind/current_sub, non-empty strings only), and
					// I-23(2) DECIDED that this detail wins over a later exec.context.current read --
					// precisely because it travelled WITH the refusal. Dropping it here made that
					// decision dead on the real wire while its unit test stayed green, because that
					// test hand-fed a {detail} object. Same shape as I-22's defect.
					// The whitelist is R's (endpoint.py WIRE_DETAIL_KEYS) and is NOT re-implemented here:
					// this is a transport, so it forwards what the wire sent, exactly. Filtering or
					// extending here would be this layer inventing a second contract.
					if (parsed.detail && typeof parsed.detail === "object" && !Array.isArray(parsed.detail)) {
						out.detail = parsed.detail;
					}
					done(out);
				} else if (parsed.ok === true && isRecord(parsed.result)) {
					if (typeof frame.session_token === 'string' && frame.session_token) authenticatedToken = frame.session_token;
					done(parsed.result);
				} else invalidReply();
			};
			// `sent` is the whole reason these three states are distinguishable: a connect() failure
			// means the letter never existed, while an error after write() means it may have been
			// created and Core may have committed it. One flag, read off whether we actually wrote.
			const onErr = (e) => {
				sock.__ifxConnected = false;
				if (pooled === sock) pooled = null;
				sock.destroy();
				done({ ok: false, error: "socket_error", message: e?.code ?? e?.message ?? String(e), sent: wrote });
			};
			const onClose = () => {
				sock.__ifxConnected = false;
				if (pooled === sock) pooled = null;
				done({ ok: false, error: "socket_closed", message: "The Office connection closed before it answered.", sent: wrote });
			};
			const asked = Number(request && request.wait_ms);
			const budget = Number.isFinite(asked) && asked > 0
				? Math.max(replyTimeoutMs, asked + 5000) // round.await keeps its own bounded-wait rule
				: SLOW_REPLY_OPS.has(request?.op) ? slowReplyTimeoutMs : replyTimeoutMs;
			const timer = setTimeout(() => onErr(new Error("endpoint reply timeout")), budget);
			let frame = request;
			if (tokenPath) {
				try {
					const tok = readFileSync(tokenPath, "utf8").trim();
					if (tok) frame = { ...request, session_token: tok };
				} catch {
				}
			}
			const line = JSON.stringify(frame) + "\n";

			sock.on("data", onData);
			sock.on("error", onErr);
			sock.on("close", onClose);
			// net.Socket#readyState is NOT a connection indicator: a brand new unconnected
			// socket already reports "open", and writing to it fails with ERR_SOCKET_CLOSED.
			// Connectivity is therefore tracked explicitly, per socket.
			const send = () => { wrote = true; sock.write(line); };
			if (sock.__ifxConnected) {
				send();
			} else {
				sock.once("connect", () => {
					sock.__ifxConnected = true;
					send();
				});
				sock.connect({ path: socketPath });
			}
		});
	}

	return {
        async acquireSerial(fields = {}) {
            if (leased || pending) return false;
            const result = await exchange({...fields, op:"host.serial.acquire"});
            if (!result?.acquired || !pooled || pooled.destroyed) {
                if (pooled) pooled.destroy();
                pooled = null;
                return result?.error ? result : false;
            }
            leased = true;
            leaseSocket = pooled;
            return true;
        },
        serialRequest: request => exchange(request),
        async releaseSerial() {
            if (leaseSocket) leaseSocket.destroy();
            pooled = null; leaseSocket = null; leased = false;
        },
		// NOTE: the second parameter is accepted only so this object is drop-in for the
		// in-process handle(request, trusted_ctx). It is intentionally UNUSED: identity is
		// fixed by the listener, so a client-side ctx must never become an authority.
		async handle(request, _trustedCtx) {
			return await exchange(request);
		},
		async close(options = {}) {
			if (options.final) finalClosed = true;
			generation += 1; for (const sock of transient) sock.destroy();
			if (runSocket) runSocket.destroy(); runSocket = null;
			if (pooled && !pooled.destroyed) pooled.destroy();
			pooled = null; leaseSocket = null; leased = false;
		},
	};
}

/** Office started this process for one job and delivers its result itself: no seat, no mailbox, no Office tools. */
export const temporaryWorker = () => process.env.OFFICE_TEMPORARY_WORKER === "1";

/** The Office home: named, inherited, or the default. */
export const officeHome = (home) => home || process.env.POSTOFFICE_HOME || join(homedir(), "office11");

/** Ask to join as this native session. Each submission has its own key, so it sees the current record. */
export async function requestJoin(home, nativeSession, reason) {
	const core = createOfficeSocket({ socketPath: join(officeHome(home), "sock", "officed.sock") });
	try {
		return await core.handle({ op: "request.create", kind: "join", reason,
			native_session: nativeSession, act_key: "join:" + randomUUID() });
	} finally { await core.close(); }
}

/** This session's connection has been replaced or revoked, so a join request starts over. */
export const isReconnectRefusal = (result) => result?.ok === false
	&& ["forbidden", "unauthorized_attempt", "stale"].includes(result.error ?? result.code);

/**
 * Where the one controlled line for this client is, and nothing else.
 *
 * Both entries (the thin CLI and the MCP server) reach the wire through this function, so "which
 * socket, which credential" cannot be answered two ways. What it does NOT decide: who the caller is.
 * The actor/binding/generation/instance in the descriptor are written by the endpoint host and are
 * fixed to the socket by the listener; they are never read from argv, never from a tool argument and
 * never put in the request body. A body that claims any of them is refused by Core, which is the
 * point -- this layer must not become a second place that believes a claim.
 *
 * Explicit descriptor wins; otherwise the box's own descriptor file. Nothing else is consulted:
 * a session that has no delivered endpoint gets `no_controlled_endpoint` and `sent: false`.
 *
 * @param {{home?: string, box?: string, descriptor?: string}} input
 * @returns {{ok: true, socketPath: string, tokenFile: string, endpoint: object}
 *          | {ok: false, error: string, message: string, state?: string, sent: false}}
 */
export function openControlledEndpoint({ home, box, descriptor, envDescriptor } = {}) {
	const inherited = envDescriptor === undefined ? (process.env.OFFICE_ENDPOINT_FILE || "") : envDescriptor;
	const wanted = typeof descriptor === "string" && descriptor ? descriptor : inherited;
	const path = wanted || (home && box ? join(home, "sock", `${box}.endpoint.json`) : "");
	if (!path) {
		return { ok: false, error: "no_controlled_endpoint", state: "not_connected", sent: false,
			message: "This session is not connected to Office: no endpoint file was delivered and no --box was given." };
	}
	if (!existsSync(path)) {
		return { ok: false, error: "no_controlled_endpoint", state: "registered_pending", sent: false,
			message: `The Office endpoint ${path} does not exist yet.` };
	}
	let d;
	try {
		d = JSON.parse(readFileSync(path, "utf8"));
	} catch (e) {
		return { ok: false, error: "endpoint_untrusted", sent: false,
			message: `Cannot read the Office endpoint ${path}: ${e?.message ?? e}` };
	}
	if (!d || typeof d !== "object" || typeof d.socketPath !== "string" || !d.socketPath) {
		return { ok: false, error: "endpoint_untrusted", sent: false,
			message: `The Office endpoint ${path} has no socketPath.` };
	}
	// The four fields the listener fixed are the identity. A descriptor missing any of them is not
	// "almost a binding"; it is a file we cannot attribute, so it is refused rather than half-used.
	const missing = ["actor", "bindingId", "instance"].filter((k) => !d[k]);
	if (!Number.isInteger(d.generation)) missing.push("generation");
	if (missing.length) {
		return { ok: false, error: "endpoint_untrusted", sent: false,
			message: `The Office endpoint ${path} is missing ${missing.join(", ")}.` };
	}
	if (box && ![d.actor, d.bindingId].includes(box)) {
		return { ok: false, error: "endpoint_actor_mismatch", sent: false,
			message: `The Office endpoint belongs to ${d.actor}, not ${box}.` };
	}
	const tokenFile = typeof d.tokenFile === "string" && d.tokenFile ? d.tokenFile : "";
	return { ok: true, path, socketPath: d.socketPath, tokenFile, endpoint: d };
}

/** The four connection flags the CLI and the MCP server take (`--k v` or `--k=v`); the rest is returned in `rest`. */
export function splitFlags(argv) {
	const names = new Set(["--home", "--box", "--descriptor", "--locale"]);
	const values = {}, rest = [];
	for (let i = 0; i < argv.length; i++) {
		const a = argv[i], eq = a.indexOf("="), head = eq > 0 ? a.slice(0, eq) : a;
		// `xxhome` is an ordinary word (a verb, a path), not `--home`; and `--home --json` is a missing
		// value, not a home called "--json" — the next token being an option says nothing was given.
		if (!head.startsWith("--") || !names.has(head)) { rest.push(a); continue; }
		const v = eq > 0 ? a.slice(eq + 1) : argv[i + 1];
		if (v === undefined || (eq < 0 && v.startsWith("--"))) throw new Error(`${head} needs a value`);
		if (eq < 0) i += 1;
		values[head.slice(2)] = v;
	}
	return { values, rest };
}

const ENDPOINT_FIELDS = ["actor", "bindingId", "generation", "instance", "hostSessionRef", "authorityRef", "socketPath", "tokenFile"];

/** Whether a connection opened for `a` still serves `b`. Any difference means Office issued this session a new one. */
export const sameEndpoint = (a, b) => Boolean(a && b && ENDPOINT_FIELDS.every((key) => a[key] === b[key]));

/** A saved descriptor file name back to its path, or "" when it is not one of ours. */
export const endpointHint = (home, name) =>
	typeof name === "string" && /^(?:[A-Za-z0-9_.-]+|~[a-f0-9]{64})\.endpoint\.json$/.test(name)
		? join(officeHome(home), "sock", name) : "";

export function nativeDescriptor(home, surface, ref) {
	if (typeof ref !== "string") return "";
	const native = surface === "opencode" ? /^ses_[A-Za-z0-9]+$/ : surface === "dsh" ?
		/^(?:session-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/ :
		["codex", "claude", "agy"].includes(surface) && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
	if (!native || !native.test(ref)) return "";
	const root = officeHome(home);
	const id = `${surface}-${ref}`;
	// Match officed's private filename namespace.
	const stem = /^[a-z0-9][a-z0-9_.-]{0,199}$/.test(id) ? id : "~" + createHash("sha256").update(id).digest("hex");
	return join(root, "sock", `${stem}.endpoint.json`);
}

/**
 * The session ID Office knows this Claude conversation by.
 *
 * Rewinding a conversation in Claude Desktop gives it a new session ID. Desktop's own record of the
 * conversation lists the IDs it had before, so the binding made under one of them still applies. Only the
 * session that record names as current may use them: a `claude` started inside it inherits the same
 * environment but is another conversation.
 */
export function claudeSessionRef(home, id, env = process.env) {
	const bound = (ref) => { const file = nativeDescriptor(home, "claude", ref); return file && existsSync(file); };
	const window = claudeWindow(home, env);
	if (bound(id)) { window?.remember(id); return id; }
	const { CLAUDE_CODE_HOST_SESSION_ID: host, CLAUDE_CODE_ACCOUNT_UUID: account, CLAUDE_CODE_ORGANIZATION_UUID: org } = env;
	if ([host, account, org].every((part) => /^[\w-]+$/.test(part ?? ""))) {
		try {
			const record = JSON.parse(readFileSync(join(homedir(), "Library/Application Support/Claude/claude-code-sessions",
				account, org, `${host}.json`), "utf8"));
			const prior = record.cliSessionId === id && [...record.priorCliSessionIds].reverse().find(bound);
			if (prior) return prior;
		} catch { /* no usable Desktop record */ }
	}
	// /clear starts another conversation in the same Claude process. The window holds the post, so the binding stays.
	const kept = window?.recall();
	return kept && bound(kept) ? kept : id;
}

/**
 * The Claude process that started this hook, named by pid and start time so that a reused pid is another window.
 * It notes which bound session that window last ran. Only a direct child of the process CLAUDE_PID names counts:
 * the variable is inherited by everything a session starts. The MCP server keeps its start-up session ID across
 * /clear and needs no note.
 */
function claudeWindow(home, env) {
	const pid = Number(env.CLAUDE_PID);
	const birth = pid > 1 && pid === process.ppid && processBirth(pid);
	if (!birth) return null;
	const file = join(dirname(nativeDescriptor(home, "claude", "00000000-0000-0000-0000-000000000000")), ".claude-wake", `window-${pid}`);
	const recall = () => { try { const [b, ref] = readFileSync(file, "utf8").split("\n"); return b === birth ? ref : ""; } catch { return ""; } };
	return {
		recall,
		remember(ref) {
			if (recall() === ref) return;
			try { mkdirSync(dirname(file), { recursive: true, mode: 0o700 }); writeFileSync(file, `${birth}\n${ref}`, { mode: 0o600 }); }
			catch { /* without the note, /clear in this window loses its post, as before */ }
		},
	};
}

/** Whether the Claude process is a headless `claude -p` run. Such a run does not start its prompt until every
 * SessionStart hook has returned, async ones included. */
export function claudeHeadless(env = process.env) {
	const pid = Number(env.CLAUDE_PID);
	const r = pid > 1 && pid === process.ppid ? spawnSync("/bin/ps", ["-p", String(pid), "-o", "args="], { encoding: "utf8" }) : null;
	return r?.status === 0 && /(^|\s)(-p|--print)(\s|$)/.test(r.stdout.trim());
}

const births = new Map();
function processBirth(pid) {
	if (!births.has(pid)) {
		const r = spawnSync("/bin/ps", ["-p", String(pid), "-o", "lstart="], { encoding: "utf8" });
		births.set(pid, r.status === 0 ? r.stdout.trim() : "");
	}
	return births.get(pid);
}

export function resolveLocale(home, explicit = "") {
	const root = officeHome(home);
	if (explicit) return normLocale(explicit);
	if (process.env.OFFICE_LOCALE) return normLocale(process.env.OFFICE_LOCALE);
	try {
		const config = JSON.parse(readFileSync(join(root, "config.json"), "utf8"));
		if (config?.panel?.locale) return normLocale(config.panel.locale);
	} catch { /* a missing or unreadable config keeps the default */ }
	return "en";
}

/** The endpoint Office wrote for this very session. A file that names another session is refused. */
export function openNativeEndpoint(home, surface, ref) {
	const located = openControlledEndpoint({ descriptor: nativeDescriptor(home, surface, ref), envDescriptor: "" });
	return !located.ok || (located.endpoint.hostSessionRef === ref && located.endpoint.bindingId === `${surface}-${ref}`)
		? located : { ok: false, error: "endpoint_untrusted", message: "The Office endpoint belongs to another session.", sent: false };
}

export function openSession({ home, box, descriptor, locale, nativeSession } = {}) {
	const root = officeHome(home);
	const lang = resolveLocale(root, locale);
	// A named home and an inherited descriptor must agree: measured before this rule, `--home /other`
	// on a session carrying OFFICE_ENDPOINT_FILE answered from the *inherited* home with no word. A
	// descriptor outside the named home is not used — that home's own, or "no endpoint", never another.
	const inherited = process.env.OFFICE_ENDPOINT_FILE || "";
	const d = resolve(root), t = inherited ? resolve(inherited) : "";
	const outside = home && t && !(t === d || t.startsWith(d + sep));
	let located;
	if (nativeSession) {
		located = openNativeEndpoint(root, nativeSession.surface, nativeSession.ref);
	} else {
		located = openControlledEndpoint({ home: root, box, descriptor, envDescriptor: outside ? "" : inherited });
	}
	if (!located.ok) {
		return { ok: false, home: root, locale: lang,
			problem: { ok: false, error: located.error, message: located.message,
				state: located.state, sent: false } };
	}
	const core = createOfficeSocket({ socketPath: located.socketPath, tokenFile: located.tokenFile });
	return { ok: true, home: root, locale: lang, endpoint: located.endpoint, core };
}
