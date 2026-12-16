#!/usr/bin/env node
// The MCP server for hosts that only take MCP tools (Claude, Codex, AGY). Tools, calls, results and the wire
// are the shared modules; identity comes from the endpoint Office issued to this session.

import { OFFICE_TOOLS, startupInstructions, toolSpecs } from "../ext/office_tool_spec.mjs";
import { createOfficeTools, validateArgs } from "../ext/office_tools.mjs";
import { renderToolResult } from "../ext/office_result.mjs";
import { claudeSessionRef, isReconnectRefusal, openSession, requestJoin, resolveLocale, sameEndpoint, splitFlags } from "../ext/office_socket.mjs";
import { releaseVersion } from "../ext/office_round.mjs";
import { askContext } from "../ext/office_host.mjs";
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";

// Same flags, same reader as the CLI: a valueless `--home` is refused here too, instead of silently
// carrying on with the default mailbox (production on a workstation).
let CFG = {};
const argv = process.argv.slice(2);
const nativeModes = new Map([["--codex-native", "codex"], ["--claude-native", "claude"], ["--agy-native", "agy"]]);
const surface = argv.map((arg) => nativeModes.get(arg)).find(Boolean);
try { CFG = splitFlags(argv.filter((arg) => !nativeModes.has(arg))).values; }
catch (e) { process.stderr.write(`office-mcp-server: ${e.message}\n`); process.exit(2); }

const sessions = new Map();
const locale = () => resolveLocale(CFG.home, CFG.locale);
const loadedVersion = releaseVersion(import.meta.url)?.version ?? null;
const joinTool = OFFICE_TOOLS.find(({ op }) => op === "request.create");
const CODEX_READ_RETRY_DELAYS_MS = [100, 200, 300, 400, 500, 500];
const UNSENT_CONNECT_ERRORS = new Set(["ENOENT", "ECONNREFUSED"]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const isUnsentConnectError = (res) => Boolean(
	res && res.ok === false && res.sent === false && res.error === "socket_error"
	&& UNSENT_CONNECT_ERRORS.has(res.message)
);

function connect(ref) {
	const key = surface ? ref : "";
	const s = openSession({ home: CFG.home, box: CFG.box, descriptor: CFG.descriptor,
		locale: locale(), nativeSession: surface ? { surface, ref } : undefined });
	const previous = sessions.get(key);
	if (s.ok && previous && sameEndpoint(previous.endpoint, s.endpoint)) {
		void s.core.close();
		return previous;
	}
	if (previous) {
		sessions.delete(key);
		void previous.core.close();
	}
	if (!s.ok) return { office: null, problem: s.problem, home: s.home };
	const session = { office: createOfficeTools({ endpoint: s.endpoint, core: s.core,
		locale }), core: s.core, endpoint: s.endpoint, home: s.home };
	sessions.set(key, session);
	return session;
}

function joinEntry(args, home, ref) {
	const invalid = validateArgs(joinTool, args);
	return invalid || requestJoin(home, { surface, ref }, args.reason);
}

/** MCP protocol mapping (backend spec §3.1): business refusal is `isError`, malformed input is not. */
function toolResult(res) {
	const rendered = renderToolResult(res, locale());
	const out = { content: rendered.content, isError: rendered.isError === true };
	// Hosts can consume either representation without bringing back the discarded internal fields.
	if (rendered.details && typeof rendered.details === "object" && !Array.isArray(rendered.details))
		out.structuredContent = rendered.details;
	return out;
}

// Claude hides MCP tools until searched, and every search is one more request. These stay in view: the to-do
// list for when the user speaks, and what each wake needs (read the letter, open its Work, deliver).
const CLAUDE_IN_VIEW = new Set(["office_work_create", "office_letter_read", "office_work_get", "office_work_publish"]);

// These replace, remove or end something that was there. Every other write adds to the record.
const CLAUDE_OVERWRITES = new Set(["office_work_update", "office_work_withdraw", "office_position_duties_set",
	"office_position_knowledge_update", "office_request_decide", "office_resource_set", "office_letter_revise",
	"office_handover_return"]);

function mcpTool(spec) {
	const tool = { name: spec.name, description: spec.description, inputSchema: spec.parameters };
	if (surface === "claude") {
		if (CLAUDE_IN_VIEW.has(spec.name)) tool._meta = { "anthropic/alwaysLoad": true };
		// Claude's plugin directory requires these. Codex asks for approval by them, so it does not get them.
		const title = spec.name.replace(/_/g, " ");
		tool.annotations = { title: title[0].toUpperCase() + title.slice(1), readOnlyHint: !spec.write,
			destructiveHint: CLAUDE_OVERWRITES.has(spec.name), openWorldHint: false };
	}
	return tool;
}

const claudeRef = () => claudeSessionRef(CFG.home, process.env.CLAUDE_CODE_SESSION_ID);

/**
 * The session this server was started for, as far as the host says so: Claude names it, the Antigravity adapter
 * passes it on when a conversation is reopened, and Codex has it on the command line of a resumed one.
 * Only the opening guidance uses it. Every call carries its own session.
 */
function startupRef() {
	if (surface === "claude") return claudeRef();
	if (surface === "agy") return process.env.OFFICE_STARTUP_SESSION;
	const parent = spawnSync("/bin/ps", ["-p", String(process.ppid), "-o", "args="], { encoding: "utf8" });
	return /\sresume\s.*?\b([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b/.exec(parent.stdout ?? "")?.[1];
}

/** A manager is told so at once. Anything slow or absent is skipped. */
async function startupContext() {
	const ref = surface && startupRef();
	const core = ref && connect(ref).core;
	return core ? askContext(core) : undefined;
}

async function handle(msg) {
	const { id, method, params } = msg;
	switch (method) {
		case "initialize":
			return {
				protocolVersion: "2024-11-05",
				capabilities: { tools: { listChanged: false } },
				serverInfo: { name: "office-tools", version: "1.1.0" },
				instructions: startupInstructions(locale(), await startupContext()),
			};
		case "tools/list": {
			// Capabilities are unknown before the first whoami, so the table is the honest full set:
			// hiding a management entry would hide it forever (no listChanged), and authorization is
			// decided per call by Core anyway.
			return { tools: toolSpecs(locale()).map(mcpTool) };
		}
		case "tools/call": {
			const name = params?.name;
			const ref = surface === "claude" ? claudeRef()
				: surface === "agy" ? params?._meta?.["antigravity.google/conversation_id"]
				: params?._meta?.threadId;
			const session = connect(ref);
			const { office: o, problem: p, home } = session;
			if (!o && p.state === "registered_pending" && surface && name === "office_request_create"
				&& params?.arguments?.kind === "join") return toolResult(await joinEntry(params.arguments, home, ref));
			if (!o) return toolResult(p);
			let activeSession = session;
			let res = await activeSession.office.callTool(name, params?.arguments);
			let joinFallback = false;
			if (surface && name === "office_request_create" && params?.arguments?.kind === "join"
				&& isReconnectRefusal(res)) {
				res = await joinEntry(params.arguments, home || CFG.home, ref);
				joinFallback = true;
			}
			if (surface === "codex" && name === "office_letter_read" && isUnsentConnectError(res)) {
				const initial = activeSession.endpoint;
				for (const delayMs of CODEX_READ_RETRY_DELAYS_MS) {
					await sleep(delayMs);
					const next = connect(ref);
					if (!next.office || !sameEndpoint(next.endpoint, initial)) break;
					activeSession = next;
					res = await activeSession.office.callTool(name, params?.arguments);
					if (!isUnsentConnectError(res)) break;
				}
			}
			if (surface && !joinFallback && res?.ok !== false && !activeSession.loaded) {
				try {
					activeSession.loading ??= activeSession.core.handle({op: "host.event", kind: "loaded",
						ts: Date.now() / 1000, version: loadedVersion, act_key: `mcp:loaded:${randomUUID()}`})
						.then(result => { if (result?.ok === true) activeSession.loaded = true; }).finally(() => { activeSession.loading = null; });
					await activeSession.loading;
				} catch { /* a failed observation must not replace the business result */ }
			}
			return toolResult(res);
		}
		case "ping":
			return {};
		default:
			if (id === undefined) return null;
			throw Object.assign(new Error(`method not found: ${method}`), { code: -32601 });
	}
}

function write(msg) { process.stdout.write(JSON.stringify(msg) + "\n"); }

let buffer = "";
process.stdin.setEncoding("utf8");
// A host stops this server by closing its stdin. Without an explicit exit the pooled socket handle
// keeps the process alive after the last answer, and the host sees a server that never shuts down.
// It must wait for answers already in flight: exiting on `end` alone drops every request the host
// piped in together with the close.
let inflight = 0;
let ending = false;
function shutdown() {
	void Promise.allSettled([...sessions.values()].map(({core}) => core.close())).then(() => process.exit(0));
}
function settled() {
	inflight -= 1;
	if (ending && inflight === 0) shutdown();
}
process.stdin.on("end", () => { ending = true; if (inflight === 0) shutdown(); });
process.on("SIGTERM", () => { ending = true; if (inflight === 0) shutdown(); });
process.stdin.on("data", (chunk) => {
	buffer += chunk;
	let nl;
	while ((nl = buffer.indexOf("\n")) >= 0) {
		const line = buffer.slice(0, nl).trim();
		buffer = buffer.slice(nl + 1);
		if (!line) continue;
		let msg;
		try { msg = JSON.parse(line); }
		catch { write({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } }); continue; }
		if (!msg || typeof msg !== "object" || Array.isArray(msg)) {
			write({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "invalid request" } });
			continue;
		}
		inflight += 1;
		Promise.resolve(handle(msg))
			.then((result) => {
				if (result === null || msg.id === undefined) return;
				write({ jsonrpc: "2.0", id: msg.id, result });
			})
			.catch((e) => {
				write({ jsonrpc: "2.0", id: msg.id ?? null,
					error: { code: e?.code ?? -32603, message: e?.message ?? String(e) } });
			})
			.finally(settled);
	}
});
