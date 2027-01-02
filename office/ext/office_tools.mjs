// The Office tool adapter: one tool call becomes one controlled request. Every host shares it.
//
// It checks the arguments against the tool's schema, fills in the Work version this session last read, and
// gives each write a key, so that a retry is the same action and never a second one. Identity comes from
// the endpoint and authority is decided by Core.

import { createHash, randomUUID } from "node:crypto";
import { DEFAULT_LOCALE, normLocale, OFFICE_TOOLS } from "./office_tool_spec.mjs";
import { officeNotRunning, outcomeOf, OUTCOMES } from "./office_result.mjs";

const BY_NAME = Object.fromEntries(OFFICE_TOOLS.map((t) => [t.name, t]));
//: parent_work_ref for something the user newly wants, which is no step of another Work.
const NEW_WORK = "new";
const OPEN_STATES = ["Planned", "Active", "Submitted"];
const TEMPORARY = /^\s*temporary(\s|$)/;
/** Writes that replace, end or deliver what a Work says, so they state the version they were decided on. */
const versioned = (op, { action, objective, acceptance }) => op === "work.publish"
	|| (op === "work.update" && (["schedule", "cancel"].includes(action)
		|| (action === "edit" && (objective !== undefined || acceptance !== undefined))));
const BUSY_RETRIES = 3;
const BUSY_BACKOFF_MS = 200;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const TEXT = {
	no_endpoint: [
		"本会话还没有接上邮局。刚登记的话稍后再试，不用另开会话。",
		"This session is not connected to Office yet. If you just joined, try again shortly. A new session is not needed."],
	unknown_tool: ["没有这个工具。", "No such tool."],
	version_required: [
		"请先用 office_work_get 读这件 Work，或填上此前读到的 expected_version。",
		"Read the Work with office_work_get, or supply expected_version from a prior read."],
	outcome_unknown: [
		"请求已发出，但没收到结果，可能已经生效。用一样的参数再调一次，不会办两次；会话若已重启且没填 operation_ref，先查有没有办成。",
		"The request was sent but no answer came back, so it may have taken effect. Call again with the same arguments; it cannot act twice. If this session has restarted and you gave no operation_ref, check for the result first."],
};

/** The same request has the same digest whatever order its fields came in. */
function digest(value) {
	const sorted = (_, v) => v && typeof v === "object" && !Array.isArray(v)
		? Object.fromEntries(Object.keys(v).sort().map((k) => [k, v[k]])) : v;
	return createHash("sha256").update(JSON.stringify(value, sorted)).digest("hex").slice(0, 32);
}

function trustedFrom(d) {
	if (!d?.actor || !d.bindingId || !Number.isInteger(d.generation) || !d.instance) return undefined;
	const lifetime = d.channelLifetimeRef ?? d.channel_lifetime_ref;
	return { actor: d.actor, binding_id: d.bindingId, generation: d.generation, instance: d.instance,
		...(lifetime && { channel_lifetime_ref: lifetime }) };
}

/** Where a value breaks the schema, or null. Covers the keywords the catalog uses. */
function invalidField(schema, value, path) {
	if (schema.anyOf && !schema.anyOf.some((item) => !invalidField(item, value, path))) return path;
	if (schema.enum && !schema.enum.includes(value)) return path;
	const type = value === null ? "null" : Array.isArray(value) ? "array" : typeof value;
	if (schema.type === "integer" ? !Number.isSafeInteger(value) : schema.type && schema.type !== type) return path;
	switch (type) {
	case "object":
		for (const key of schema.required ?? [])
			if (!Object.hasOwn(value, key)) return `${path}.${key}`;
		for (const [key, child] of Object.entries(value)) {
			const field = `${path}.${key}`;
			if (Object.hasOwn(schema.properties ?? {}, key)) {
				const invalid = invalidField(schema.properties[key], child, field);
				if (invalid) return invalid;
			} else if (schema.additionalProperties === false) return field;
		}
		return null;
	case "array":
		if (value.length > (schema.maxItems ?? Infinity)) return path;
		for (let i = 0; schema.items && i < value.length; i++) {
			const invalid = invalidField(schema.items, value[i], `${path}[${i}]`);
			if (invalid) return invalid;
		}
		return null;
	case "number":
		return value >= (schema.minimum ?? -Infinity) && value <= (schema.maximum ?? Infinity) ? null : path;
	default:
		return null;
	}
}

const isBlank = (v) => v === undefined || v === null || (typeof v === "string" && !v.trim());

/** A refusal to show the model, or null. A field the tool does not have is refused, never dropped. */
export function validateArgs(tool, args = {}) {
	const { properties = {}, required: always = [] } = tool.parameters ?? {};
	const required = [...always];
	if (tool.op === "work.publish" && !args.files?.length) required.push("note");
	// Office knows whether a reply is the answer its reader asked for; only the sender knows about a new letter.
	if (tool.op === "letter.send" && isBlank(args.reply_to)) required.push("intent");
	const unknown = Object.keys(args).filter((k) => !Object.hasOwn(properties, k));
	const missing = required.filter((k) => isBlank(args[k]));
	let invalid;
	if (!unknown.length && !missing.length) {
		invalid = invalidField(tool.parameters ?? {}, args, "arguments");
		const parent = args.parent_work_ref;
		// A temporary worker's receipt goes to the Work it helps, so it cannot be a new thing of its own.
		if (!invalid && parent && (parent !== NEW_WORK
			|| (tool.op === "work.create" && TEMPORARY.test(args.assignee) && !args.recurrence))) {
			const match = /^(prj-[0-9]+)\/W[0-9]+$/.exec(parent);
			if (!match || (args.project_ref && args.project_ref !== match[1])) invalid = "arguments.parent_work_ref";
		}
		if (!invalid) return null;
	}
	const allowed = Object.keys(properties);
	const choices = properties[invalid?.slice("arguments.".length)]?.enum;
	const [error, zh, en] = unknown.length ? ["unknown_arguments", `不认识的字段 ${unknown.join("、")}`, `unknown field ${unknown.join(", ")}`]
		: missing.length ? ["missing_required_arguments", `缺少 ${missing.join("、")}`, `missing ${missing.join(", ")}`]
		: ["invalid_arguments", `${invalid} 不符合要求${choices ? `，只能填 ${choices.join("、")}` : ""}`,
			`${invalid} is not valid${choices ? `; use one of ${choices.join(", ")}` : ""}`];
	const asksFor = ["work.create", "work.update"].includes(tool.op) && (missing.includes("parent_work_ref") || invalid === "arguments.parent_work_ref");
	return { ok: false, error, sent: false, allowed,
		...(unknown.length && { unknown }), ...(missing.length && { missing }),
		message_zh: `${tool.name}：${zh}，没有发出。可填：${allowed.join("、") || "无"}${required.length ? `；必填：${required.join("、")}` : ""}。${asksFor ? "parent_work_ref 填它为之而做的大 Work 的完整编号，如 prj-1/W17；用户要的新事填 new。派临时工必须填编号。" : ""}`,
		message_en: `${tool.name}: ${en}. Nothing was sent. Fields: ${allowed.join(", ") || "none"}${required.length ? `; required: ${required.join(", ")}` : ""}.${asksFor ? " parent_work_ref is the full ID of the big Work this is for, e.g. prj-1/W17, or new for a new thing the user wants. A temporary worker needs an ID." : ""}` };
}

/** The request for one call. A few fields and actions have a plainer name in the tool than in Core. */
export function buildBody(tool, args) {
	const { operation_ref, ...body } = args;
	const rename = (from, to) => {
		if (!Object.hasOwn(body, from)) return;
		body[to] = body[from];
		delete body[from];
	};
	rename("reviewer", "review");
	rename("project_folder", tool.op.startsWith("work.") ? "scope" : "workspace_ref");
	body.op = tool.op;
	switch (tool.op) {
	case "letter.send":
		body.intent ??= "reply";
		break;
	case "letter.revise":
		rename("to", "box");
		body.box = body.box.replace(/^@/, "");
		if (body.retract) body.op = "letter.retract";
		delete body.retract;
		break;
	case "request.create":
		if (body.kind === "project_folder") body.kind = "workspace";
		if (body.params?.project_folders) {
			const { project_folders: workspace_refs, ...params } = body.params;
			body.params = { ...params, workspace_refs };
		}
		break;
	case "request.decide":
		if (body.decision === "withdraw" || body.decision === "revoke")
			return { op: `request.${body.decision}`, request_ref: body.request_ref };
		break;
	case "work.create": {
		const { parent_work_ref: parent } = body;
		if (parent === NEW_WORK) delete body.parent_work_ref;
		else if (parent) body.project_ref ??= parent.split("/")[0];
		break;
	}
	case "work.update":
		if (body.action === "withdraw")
			return { op: "work.withdraw", work_ref: body.work_ref, sub_ref: body.sub_ref };
		if (body.action === "wait" || body.action === "cancel") rename("note", "reason");
		break;
	case "position.duties.set":
		if (body.action === "return") return { op: "handover.return", position: body.position };
		delete body.action;
		break;
	case "work.list":
		if (isBlank(body.query)) body.state ??= OPEN_STATES;
		break;
	case "usage.read":
		body.limit ??= 50;
		break;
	case "letter.read":
		if (tool.name === "office_letter_list") body.limit ??= 50;
		else body.accept_on_read = true;
		break;
	case "office.context":
		body.include_todo ??= false;
		body.shown = true;          // The model reads this answer. What a host asks for itself is not all shown to it.
		break;
	}
	return body;
}

function clip(text) {
	const chars = Array.from(text ?? "");
	return chars.length > 80 ? chars.slice(0, 80).join("") + "…" : text;
}
const previewWork = (item) => ({ ...named(item), objective: clip(item.objective) });
//: A Work names its project folder the way the tools take it.
const named = ({ scope, ...work }) => (scope === undefined ? work : { ...work, project_folder: scope });

export function createOfficeTools({ endpoint, core, locale = () => DEFAULT_LOCALE } = {}) {
	const trusted = trustedFrom(endpoint);
	const refuse = (error, text) =>
		({ ok: false, error, message: TEXT[text][normLocale(locale()) === "en" ? 1 : 0], sent: false });
	//: Work -> the version this session has read in full, or written. A list preview does not count.
	const versions = new Map();
	//: Writes whose outcome is unknown, by the call that made them. Repeating the call sends the same request.
	const unresolved = new Map();

	function observe(result) {
		const ref = result?.work_ref;
		if (ref && Number.isInteger(result.version) && result.version >= (versions.get(ref) ?? 0))
			versions.set(ref, result.version);
	}

	async function send(body) {
		for (let tries = 0; ; tries++) {
			let res;
			try {
				res = await core.handle(body, trusted);
			} catch (e) {
				return { ok: false, error: e?.code ?? "core_error", message: e?.message ?? String(e), detail: e?.detail };
			}
			if (res?.ok !== false || res.error !== "busy" || tries === BUSY_RETRIES) return res;
			await sleep(BUSY_BACKOFF_MS * (tries + 1));
		}
	}

	async function write(tool, args) {
		const call = digest([tool.name, args]);
		const pending = unresolved.get(call);
		const body = pending ?? buildBody(tool, args);
		if (!pending) {
			const dated = versioned(tool.op, args);
			if (body.expected_version === undefined && versions.has(body.work_ref) && (dated || body.op === "work.withdraw"))
				body.expected_version = versions.get(body.work_ref);
			if (dated && body.expected_version === undefined)
				return refuse("work_version_required", "version_required");
			// An operation_ref, or the Work version and fields, give the same key again after a restart.
			const ref = args.operation_ref?.trim();
			body.act_key = ref ? `opref:${tool.op}:${digest(ref)}`
				: dated ? `workv:${digest(body)}` : `${trusted.actor}:${tool.op}:${randomUUID()}`;
		}
		const res = await send(body);
		// Losing authority on a retry, or not getting it out, says nothing about the first attempt.
		if (outcomeOf(res) === OUTCOMES.unknown || (pending && (res.error === "unauthorized_attempt" || officeNotRunning(res)))) {
			unresolved.set(call, body);
			const { message_en, message_zh, ...rest } = res ?? {};
			return { ...rest, ...refuse("outcome_unknown", "outcome_unknown"), sent: true };
		}
		// A retry that was busy or never left does not settle the first attempt either.
		if (res.ok !== false || (res.error !== "busy" && res.sent !== false)) {
			for (const [key, saved] of unresolved) if (saved.act_key === body.act_key) unresolved.delete(key);
		}
		// One step past what this session read is its own change. Further on, someone else changed the Work too.
		// A new round is what this session just asked for.
		if (res.ok !== false && (tool.op === "work.create" || body.action === "again" || body.expected_version !== undefined
			|| (tool.op === "work.update" && res.version <= versions.get(res.work_ref) + 1))) observe(res);
		return tool.op.startsWith("work.") ? named(res) : res;
	}

	async function callTool(name, given) {
		const tool = BY_NAME[name];
		if (!tool) return refuse("unknown_tool", "unknown_tool");
		// Some hosts send null for a field the model left out.
		const args = Object.fromEntries(Object.entries(structuredClone(given ?? {})).filter(([, v]) => v !== null && v !== undefined));
		const invalid = validateArgs(tool, args);
		if (invalid) return invalid;
		if (tool.op === "work.publish") args.files ??= [];
		if (!trusted) return refuse("no_controlled_endpoint", "no_endpoint");
		if (tool.write) return write(tool, args);
		const res = await send(buildBody(tool, args));
		if (res?.ok === false) return res;
		if (tool.op === "work.get") {
			observe(res);
			if (Number.isInteger(res?.version)) return { ...named(res), work_version: res.version };
		}
		// A letter that starts or returns a round carries the Work it is about: no second read before writing to it.
		if (tool.op === "letter.read" && res?.letter?.work)
			observe({ work_ref: res.letter.work.work_ref, version: res.letter.work.work_version });
		if (tool.op === "work.list" && Array.isArray(res?.items)) return { ...res, items: res.items.map(previewWork) };
		return res;
	}

	return { callTool };
}
