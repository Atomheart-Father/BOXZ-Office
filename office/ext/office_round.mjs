/**
 * The delivery calls a host adapter makes over its controlled connection.
 *
 * A call resolves to Core's own result, to `{ok:false, code, message}` when Core refused, or to
 * `{ok:false, unknown:true, code, message}` when the connection failed before the answer. An unknown
 * outcome is neither a success nor a refusal. Identity is the connection's, never a request field.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createOfficeSocket, openControlledEndpoint } from "./office_socket.mjs";

const TRANSPORT_UNKNOWN = new Set(["socket_error", "socket_closed", "no_socket_path", "transport_unknown"]);
const SEND_PROTOCOL = new Set(["round.begin", "round.record_payload", "round.await"]);
const ALWAYS_NAME_UNIT = new Set(["round.owner.register", "round.payload"]);

/** The endpoint described by this file, or null. */
export function readDescriptor(file) {
  return openControlledEndpoint({ descriptor: String(file || ""), envDescriptor: "" }).endpoint ?? null;
}

/** No answer, or one that says nothing about the fact asked for. Ask again later. */
export function isTransient(result) {
  const code = result?.code ?? result?.error;
  return Boolean(result?.unknown || result?.credential_changed || TRANSPORT_UNKNOWN.has(code)
    || ["busy", "outcome_unknown", "internal"].includes(code));
}

/** The frame needs no further receipt: Office took it, has it no more, or this session no longer carries its address. */
export const isWakeTaken = (ack) => ack?.taken === true || ack?.code === "not_found" || ack?.reason_code === "unit_not_carried";

/** Office confirmed this session as the owner of the unit's channel. `seat` is the binding it must be. */
export const isOwner = (owner, { actor, unit, seat }) => Boolean(owner && owner.ok !== false && !owner.revoked
  && owner.actor === actor && owner.box === unit && owner.owner_token && owner.binding_id && owner.instance
  && Number.isInteger(owner.binding_gen) && owner.binding_gen > 0
  && (!seat || ["binding_id", "binding_gen", "instance"].every((key) => owner[key] === seat[key])));

/** The first line of a message names its round, so a host's own history can be matched to it. */
export const wakeText = (token, text) => `[Office wake ${token}]\n${text}`;
export const wakeMarker = (text) => text?.split("\n", 1)[0];
export const wakeTokens = (text) => [...String(text ?? "").matchAll(/\[Office wake ([a-f0-9]{32})\]/g)].map((match) => match[1]);

/**
 * Open a round for this frame and freeze the exact text in Core, before anything reaches the host.
 * Every host goes through here. Without `ok` nothing was sent: `stale` means the mail changed and a
 * new frame will come; a `token` names a round the caller may reject. A staged round has none: the host
 * settles it when it resumes.
 */
export async function captureRound(client, {unit, channel, frame, owner, attemptKey, textFor, stage}) {
  const round = await client.begin(unit, channel, frame, owner);
  if (![true, 1, false, 0].includes(round?.created) || round.refused) return {reason: "begin", refusal: round};
  if (!round.created) return {reason: "stale_frame", stale: true};
  const {token, deliver, carry} = round;
  if (typeof token !== "string" || !token) return {reason: "begin"};
  const refs = Array.isArray(deliver) && deliver.length && Array.isArray(carry) ? [...deliver, ...carry] : [];
  if (!refs.length || new Set(refs).size !== refs.length || refs.length !== frame.refs.length
      || !refs.every((ref) => frame.refs.includes(ref) && /^[a-f0-9]{64}$/i.test(round.content_sha256?.[ref] || "")))
    return {reason: "refs", token};
  const text = textFor ? textFor(token, refs) : frame.text;
  const captured = {token, owner, attempt: attemptKey(token), anchor: deliver[0], refs, text};
  if (stage && !await stage(captured)) return {reason: "serial"};
  const saved = await client.recordPayload(unit, token, captured.anchor, captured.attempt, text);
  if (saved?.recorded !== true || saved.text_available !== true || saved.text_matches !== true || saved.conflict !== false)
    return {reason: "payload", ...(stage ? {} : {token})};
  return {ok: true, ...captured};
}

export function createRoundClient({ socketPath, tokenFile } = {}) {
  const sock = createOfficeSocket({ socketPath, tokenFile });
  let connBox = "";

  async function call(op, fields) {
    const wire = { ...fields, op };
    if (SEND_PROTOCOL.has(op)) wire.send_protocol = 1;
    // The caller's own mailbox is the default unit.
    if (op.startsWith("round.") && !ALWAYS_NAME_UNIT.has(op) && (!wire.unit || wire.unit === connBox)) delete wire.unit;
    let got;
    try { got = await sock.handle(wire); }
    catch (e) { return { ok: false, unknown: true, code: "transport_unknown", message: String(e?.message || e) }; }
    if (got?.ok !== false) return got ?? null;
    const code = String(got.error || got.code || "internal");
    return {
      ok: false, code, message: String(got.message || ""),
      ...(got.reason_code ? { reason_code: got.reason_code } : {}),
      ...(got.detail ? { detail: got.detail } : {}),
      ...(got.credential_changed ? { credential_changed: true } : {}),
      ...(TRANSPORT_UNKNOWN.has(code) ? { unknown: true } : {}),
    };
  }

  return {
    setConnBox(box) { connBox = String(box || ""); return this; },
    close: (options) => sock.close(options),
    acquireSerial: () => sock.acquireSerial({ send_protocol: 1 }),
    releaseSerial: () => sock.releaseSerial(),
    async serialState(op, state) {
      const out = await sock.serialRequest({ op: `host.serial.${op}`, ...(state ? { state } : {}) });
      if (out && out.ok !== false) return out;
      const error = Error("serial state unknown");
      error.serialReadRetryable = op === "read" && isTransient(out);
      error.serialWriteDisconnected = op === "write" && ["socket_error", "socket_closed"].includes(out?.error);
      throw error;
    },

    context: () => call("office.context", { summary: true }),

    /** Wait for the wake frames of this binding. `skip` names frames the caller is already handling. */
    awaitFrames: ({ waitMs, unit, skip, toolMail } = {}) => call("round.await", {
      wait_ms: waitMs, unit, ...(toolMail ? { tool_mail: true } : {}),
      ...(skip?.length ? { skip: skip.filter((key) => typeof key === "string" && key) } : {}),
    }),
    /** Call only after the host took the frame: this clears the pending delivery. */
    wakeAck: (unit, dueKey, dueVersion) => call("wake.ack", { unit, due_key: dueKey, due_version: dueVersion }),

    begin: (unit, channel, frame, ownerToken) => call("round.begin", {
      unit, channel, ...(ownerToken ? { owner_token: ownerToken } : {}),
      ...(frame ? { expected_refs: frame.refs, due_version: frame.due_version } : {}),
    }),
    recover: (unit) => call("round.recover", { unit }),
    roundState: (unit, token, nativeRef) => call("round.payload", { unit, token, native_ref: nativeRef }),
    /** Freeze the exact text before sending it. */
    recordPayload: (unit, token, ref, attemptKey, text) =>
      call("round.record_payload", { unit, token, ref, attempt_key: attemptKey, text }),
    authorizeSend: (unit, token, attemptKey, sendId, { previousSendId, ownerToken } = {}) =>
      call("round.authorize_send", { unit, token, attempt_key: attemptKey, send_id: sendId,
        previous_send_id: previousSendId, owner_token: ownerToken }),
    /** The host accepted the message. */
    recordAdmission: (unit, token, harnessRef, fallback, beforeEnqueue, sendId) =>
      call("round.record_admission", { unit, token, harness_ref: harnessRef, fallback,
        ...(beforeEnqueue ? { before_enqueue: true, send_id: sendId } : {}) }),
    /** The host really started on it. */
    runBegin: (unit, token, ownerToken, harnessRef, nativeText) =>
      call("round.run.begin", { unit, token, owner_token: ownerToken, harness_ref: harnessRef, native_text: nativeText }),
    settle: (unit, token, status = "accepted", harnessRef) =>
      call("round.settle", { unit, token, status, harness_ref: harnessRef }),
    consume: (unit, event, ownerToken, roundToken) =>
      call("round.consume", { unit, event, owner_token: ownerToken, round_token: roundToken }),
    endNative: (nativeRef) => call("round.run.end", { native_ref: nativeRef }),

    ownerRegister: (unit, expectedGen) => call("round.owner.register", { unit, expected_owner_gen: expectedGen }),
    ownerShow: (unit) => call("round.owner.show", { unit }),
    ownerRevoke: (unit, owner) => call("round.owner.revoke", { unit, owner_token: owner.owner_token, owner_gen: owner.owner_gen }),

    /** One observed fact. Its native identifiers make the key, so a retry of the same fact is the same action. */
    hostEvent: (kind, ts, fields = {}) => {
      const facts = [kind, fields.attempt_id, fields.native_id, fields.turn_id, fields.version, ts];
      const key = `pi:${connBox || "-"}:host.event:` + facts.filter((v) => v !== undefined && v !== null && v !== "").join(":");
      return call("host.event", { ...fields, kind, ts, act_key: fields.act_key || key });
    },
    /** Native usage. The host's own message id is the entry id, so a repeat is counted once. */
    usageRecord: (entries, actKey) => call("usage.record", { entries, act_key: actKey }),
  };
}

/** The release this module was loaded from, or null when its export record is missing or inconsistent. */
export function releaseVersion(moduleUrl) {
  try {
    const root = dirname(dirname(dirname(fileURLToPath(moduleUrl))));
    const src = JSON.parse(readFileSync(join(root, "DEPLOY_SOURCE.json"), "utf8"));
    const exported = /^git archive ([0-9a-f]{7,40}) /i.exec(String(src.export || ""));
    if (/^[0-9a-f]{40}$/.test(src.commit) && exported && src.commit.startsWith(exported[1])) return { version: src.commit, root };
  } catch { /* not a release export */ }
  return null;
}
