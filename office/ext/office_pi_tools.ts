// The shared Office tools, registered as native Pi tools. A host only decides how a tool is registered and
// what an answer looks like. Without a delivered endpoint a call answers `no_controlled_endpoint`.

import { existsSync } from "node:fs";
import { join } from "node:path";
import { createOfficeTools, validateArgs } from "./office_tools.mjs";
import { createOfficeSocket, isReconnectRefusal, officeHome, openControlledEndpoint, requestJoin, resolveLocale, sameEndpoint } from "./office_socket.mjs";
import { renderToolResult } from "./office_result.mjs";
import { piEndpointIdentity } from "./office_pi_session.mjs";
import { toolSpecs, TOOL_NAMES } from "./office_tool_spec.mjs";
import { sessionGuide } from "./office_host.mjs";
import TOOL_TEXT from "./office_tool_text.json" with { type: "json" };

export default function officePiTools(pi: any, options: { scope?: "join" | "full"; home?: string; session?: (ctx: any) => {ref: string; session_ref: string} } = {}) {
	const full = options.scope !== "join";
	const home = officeHome(options.home);
	const locale = () => resolveLocale(home);
	const mine = new Set<string>(TOOL_NAMES);

	let live: { endpoint: any; office: any; socket: any } | undefined;
	const GUIDED = "office_work_create";
	const guide = sessionGuide(locale);
	const guidance = () => [guide.text()].filter(Boolean);
	const closeLive = () => {
		const l = live;
		live = undefined;
		try { l?.socket?.close?.(); } catch { }
	};

	/**
	 * The endpoint is the one this session's host delivered (`OFFICE_ENDPOINT_FILE`), read through the shared
	 * locator -- shape, the four trusted fields and the actor/box agreement are its rules, not ours. A rebind
	 * or a host restart changes the key, so the connection is rebuilt instead of reused. Nothing here scans a
	 * directory or invents a path: no delivered descriptor means "no controlled endpoint".
	 */
	function current(ctx: any) {
		// Office removes its socket when it stops; this session's own connection is not in question then,
		// and what it already sent without an answer is still remembered there.
		if (!existsSync(join(home, "sock", "officed.sock")))
			return live ? { office: live.office } : { error: "socket_error", message: "ENOENT" };
		const delivered = process.env.OFFICE_ENDPOINT_FILE || "";
		const located = openControlledEndpoint({ home, descriptor: delivered });
		if (!located.ok) {
			closeLive();
			return { error: located.error, state: located.state, message: located.message };
		}
		const e = located.endpoint as Record<string, unknown>;
		const session = options.session?.(ctx)?.session_ref || ctx?.sessionManager?.getSessionFile?.() || '';
		if (piEndpointIdentity(home, located.path, session, e) !== 'same') {
			closeLive();
			return {error: 'no_controlled_endpoint', state: 'not_connected'};
		}
		if (live && sameEndpoint(live.endpoint, e)) return { office: live.office };
		closeLive();
		const socket = createOfficeSocket({ socketPath: located.socketPath, tokenFile: located.tokenFile });
		live = { endpoint: e, socket, office: createOfficeTools({ endpoint: e, core: socket, locale }) };
		return { office: live.office };
	}

	async function call(name: string, args: Record<string, unknown>, ctx: any) {
		const l = current(ctx);
		if (l.error) {
			return { ok: false, error: l.error, state: l.state, message: l.message, sent: false };
		}
		return l.office.callTool(name, args);
	}

	async function nativeJoin(params: Record<string, unknown>, ctx: any) {
		const session = options.session?.(ctx);
		if (!session?.ref || !session.session_ref)
			return { ok: false, error: "no_controlled_endpoint", sent: false };
		return requestJoin(home, {surface: "pi", ...session}, params.reason);
	}

	function register(activate: boolean) {
		const list = toolSpecs(locale()).filter(s => full || s.name === "office_request_create");
		for (const spec of list) {
			pi.registerTool({
				name: spec.name,
				label: spec.name,
				description: full ? spec.description : TOOL_TEXT._office_join.description[locale()],
				parameters: spec.parameters as never,
				// Pi has no startup instructions like an MCP host; a tool's guidelines are its place for them.
				...(full && spec.name === GUIDED ? { promptGuidelines: guidance() } : {}),
				async execute(_toolCallId: string, params: Record<string, unknown>, _signal: any, _update: any, ctx: any) {
					if (!full) {
						const invalid = validateArgs(spec, params ?? {});
						if (invalid) return renderToolResult(invalid, locale()) as never;
						if (params?.kind !== "join") return renderToolResult({ok: false, error: "no_controlled_endpoint", sent: false}, locale()) as never;
						return renderToolResult(await nativeJoin(params, ctx), locale()) as never;
					}
					const result = await call(spec.name, params, ctx);
					if (spec.name === "office_request_create" && params?.kind === "join" && isReconnectRefusal(result))
						return renderToolResult(await nativeJoin(params, ctx), locale()) as never;
					return renderToolResult(result, locale()) as never;
				},
			});
		}
		const names = list.map(s => s.name);
		if (!activate) return;
		// Registration can succeed before Pi is ready to activate tools.
		let active: string[] = [];
		try { active = pi.getActiveTools() ?? []; } catch { /* Pi is still loading. */ }
		try { pi.setActiveTools([...new Set([...active.filter(n => !mine.has(n)), ...names])]); } catch { /* as above */ }
	}
	register(true);
	try {
		pi.on?.("before_agent_start", async (event: any, ctx: any) => {
			if (full && !current(ctx).error) await guide.ask(live!.socket);
			register(false);
			// Pi collected this run's guidelines before asking us. Put the same text there, or the prompt
			// changes on the second run and the whole conversation is read again uncached.
			const collected = event?.systemPromptOptions?.toolGuidelines;
			if (full && collected) collected[GUIDED] = guidance();
		});
	} catch { }
	return () => register(true);
}
