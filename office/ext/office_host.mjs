// What every host adapter reports in the same shape. An adapter copies what its host said; Core decides what it means.

import { sessionInstructions } from "./office_tool_spec.mjs";

/** Who Office says this session is, or undefined when it does not answer at once. */
export function askContext(core) {
	const read = core.handle({ op: "office.context", include_todo: false }).then((res) => res?.result ?? res, () => undefined);
	return Promise.race([read, new Promise((late) => { setTimeout(late, 1500).unref?.(); })]);
}

/**
 * The guidance for a host that builds its prompt for each run. Ask before the run, then read the text.
 * The shared tools stay as first told: a new one comes with a later answer, and the cached prompt keeps its value.
 */
export function sessionGuide(locale) {
	let context;
	return {
		async ask(core) { const now = await askContext(core); if (now?.positions) context = context ? { ...now, shared_tools: context.shared_tools } : now; },
		text: () => sessionInstructions(locale(), context),
	};
}

/** The host's own code and words for a failed turn. Whether that means the quota is used up is Core's call. */
export function hostError(...parts) {
	const text = parts.filter((part) => typeof part === "string" || Number.isInteger(part)).join(": ").slice(0, 600);
	return text ? { error: text } : {};
}

export const httpStatus = (value) => Number.isInteger(value) && value >= 100 && value <= 599 ? { status: value } : {};

const SKILL_FILE = /([\w-]+)\/SKILL\.md\b/g;
const READS = /(^|[\s"'(])(cat|sed|head|tail|less|more|bat|nl)\s/;

/**
 * The Skill a tool call opens: by the host's own Skill tool, or by reading its SKILL.md with a file or shell tool.
 * "" for anything else, including a search or a change that touches Skill files. Each step of a shell command counts by itself.
 */
export function openedSkill(tool, input) {
	const name = String(tool ?? "").toLowerCase();
	if (name === "skill") return String(input?.skill ?? input?.name ?? input?.id ?? "").split(":").pop().trim();
	const command = [input?.command ?? input?.cmd ?? input?.CommandLine].flat().join(" ");
	const read = command ? command.split(/[;|&\n]/).filter((step) => READS.test(step) && !/\bsed\s+(-\S+\s+)*-i/.test(step)).join("\n")
		: /read|view|open/.test(name) ? JSON.stringify(input ?? "") : "";
	const found = new Set(Array.from(read.matchAll(SKILL_FILE), ([, skill]) => skill));
	return found.size === 1 ? [...found][0] : "";
}

/** A Skill the person opened by typing its name. No tool runs: Pi and DeepSeek Harness put its text in the message, in a tag that names it. */
export const typedSkill = (content) => ({ name: /^<skill(?:_content)? name="([^"]+)"/.exec([content].flat()[0]?.text ?? content)?.[1] });

/** Tell Office a Skill was opened, so the App can show when each was last used. */
export function reportSkill(client, tool, input, at, ids) {
	const skill = openedSkill(tool, input);
	if (skill) void Promise.resolve(client.hostEvent("skill_opened", at, { ...ids, skill })).catch(() => {});
}

// A finished job recorded once is delivered by the same call that creates it.
const RECEIPT_FIELDS = { office_work_publish: "sub_ref", office_work_create: "sub_ref", office_work_review: "review_ref" };

/** The submission or review a finished tool call made, from its result as an object or as text; "" for anything else. */
export function receiptRef(tool, result) {
	const name = Object.keys(RECEIPT_FIELDS).find((known) => String(tool ?? "").includes(known));
	if (!name) return "";
	let body = result;
	if (typeof body === "string") try { body = JSON.parse(body); } catch { return ""; }   // a refusal is prose
	const ref = body?.ok !== false && body?.[RECEIPT_FIELDS[name]];
	return typeof ref === "string" ? ref.trim() : "";
}

const count = (n) => typeof n === "number" && Number.isFinite(n) && n >= 0 ? Math.round(n) : undefined;

/**
 * One model call's usage, from the host's own message id and counts, or null when it counted nothing.
 * Tokens written to the cache are input, and reasoning is output. A call that produced exactly one Work
 * receipt belongs to that receipt.
 */
export function usageEntry({ id, at, model, refs, input, cacheWrite, output, reasoning, cache }) {
	const add = (base, extra) => count(base) === undefined ? undefined : count(base) + (count(extra) ?? 0);
	const tokens = { in: add(input, cacheWrite), out: add(output, reasoning), cache: count(cache) };
	if (!id || !Object.values(tokens).some(Boolean)) return null;
	const [ref] = refs?.size === 1 ? refs : [];
	return { entry_id: id, tokens, ...(Number.isFinite(at) ? { at } : {}),
		...(typeof model === "string" && model ? { model } : {}), ...(ref ? { ref } : {}) };
}
