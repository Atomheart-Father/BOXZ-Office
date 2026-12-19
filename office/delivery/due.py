"""`due`: every "judge this later" fact, as rows — one table, no polling."""
from __future__ import annotations

import json
import time
from urllib.parse import quote

#: A kind outside this list is refused: nothing would ever ask for it.
KINDS = ("batch", "tool_hang", "wait_deadline", "idle_work", "cooldown", "work_periodic", "work_digest")

#: How long a running call goes before each look at its processes.
TOOL_LOOK_SECONDS = 600.0

#: `armed` waits; `fired` had its time come and was judged; `cleared` lost its reason.
STATES = ("armed", "fired", "cleared")


class DueRefused(Exception):
    """A write this module will not make, with a machine-readable reason.

    Not a Core error: nothing here reads or writes Core, so a caller that gets this has a bad
    argument or a stale version, not a business refusal from the record.
    """

    def __init__(self, code, message, **fields):
        self.code = code
        self.message = message
        self.fields = fields
        super().__init__("%s: %s" % (code, message))


def now() -> float:
    """The one clock. A caller that passes its own instant passes a float in epoch seconds."""
    return time.time()


# --------------------------------------------------------------------------- keys

def due_key(kind: str, subject: str) -> str:
    """`<kind>:<subject>` — the one spelling, so `batch:alice` cannot also be written `batch/alice`."""
    if kind not in KINDS:
        raise DueRefused("invalid_kind", "unknown due kind %r (one of %s)" % (kind, ", ".join(KINDS)))
    if not isinstance(subject, str) or not subject.strip():
        raise DueRefused("invalid_subject", "subject_ref must be a non-empty logical unit")
    if "\x00" in subject:
        raise DueRefused("invalid_subject", "subject_ref %r cannot carry a NUL" % (subject,))
    # The subject may hold colons (`tool_hang:<binding>:<turn>:<call>`); the kind ends at the first one.
    return "%s:%s" % (kind, subject)


# --------------------------------------------------------------------------- reads

def _row(conn, key):
    return conn.execute("SELECT * FROM due WHERE due_key=?", (key,)).fetchone()


def _out(row):
    """One row as a plain dict, payload parsed.

    `payload` stays a dict even when the column is empty, because every caller that fires a row
    reads `.payload.get(...)` and a None there would turn a real deadline into a crash at the worst
    moment. A malformed payload is reported as `{}` rather than raised: the deadline itself is
    still valid, and refusing to say when it is due would be worse than losing its annotations.
    """
    if row is None:
        return None
    keys = row.keys()
    payload = _payload(row)
    return {
        "due_key": row["due_key"],
        "kind": row["kind"],
        "subject_ref": row["subject_ref"],
        "owner_ref": row["owner_ref"],
        "due_at": row["due_at"],
        "state": row["state"],
        "version": row["version"],
        "fire_count": row["fire_count"],
        "last_fired_at": row["last_fired_at"],
        "binding_id": row["binding_id"] if "binding_id" in keys else None,
        "binding_gen": row["binding_gen"] if "binding_gen" in keys else None,
        "payload": payload,
        "updated_at": row["updated_at"],
    }


def _payload(row) -> dict:
    """One row's payload as a dict; a malformed value is `{}` rather than a raise.

    A lost annotation is cheaper than a deadline nobody can read, and every caller that fires a row
    does `.get(...)` on it.
    """
    try:
        payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def get(conn, key: str):
    """One row, or None. Read-only; no side effects, so it is safe inside a caller's read txn."""
    return _out(_row(conn, key))


def armed_rows(conn, *, at=None, kinds=None):
    """Yield armed facts in deadline order, optionally stopping at a time or restricting kinds."""
    where = ["state='armed'"]
    values = []
    if at is not None:
        where.append("due_at<=?")
        values.append(float(at))
    if kinds is not None:
        wanted = tuple(dict.fromkeys(k for k in kinds if isinstance(k, str) and k))
        if not wanted:
            return
        where.append("kind IN (%s)" % ",".join("?" for _ in wanted))
        values.extend(wanted)
    for row in conn.execute("SELECT * FROM due WHERE " + " AND ".join(where) + " ORDER BY due_at,due_key", values):
        yield _out(row)


def due_rows(conn, at: float | None = None, *, kinds=None) -> list:
    """Read the armed rows already due at `at` (the current time by default)."""
    return list(armed_rows(conn, at=now() if at is None else at, kinds=kinds))


# --------------------------------------------------------------------------- writes

def _insert(conn, key, kind, subject, due_at, owner, payload, binding_id, binding_gen, at):
    conn.execute(
        "INSERT INTO due(due_key, kind, subject_ref, owner_ref, due_at, state, version, fire_count,"
        " last_fired_at, binding_id, binding_gen, payload_json, updated_at)"
        " VALUES(?,?,?,?,?,'armed',1,0,NULL,?,?,?,?)",
        (key, kind, subject, owner, due_at, binding_id, binding_gen,
         json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), at))
    return 1


def arm(conn, kind: str, subject: str, due_at: float, *, owner_ref=None, payload=None,
        binding_id=None, binding_gen=None, now_ts: float | None = None) -> dict:
    """Arm (or re-arm) one deadline; returns the row that is now armed, with its version."""
    at = now() if now_ts is None else float(now_ts)
    key = due_key(kind, subject)
    due_at = _finite(due_at, "due_at")
    existing = _row(conn, key)
    if existing is None:
        _insert(conn, key, kind, subject, due_at, owner_ref, payload, binding_id, binding_gen, at)
        return _out(_row(conn, key))
    version = int(existing["version"]) + 1
    same_generation = binding_gen is None or binding_gen == existing["binding_gen"]
    conn.execute(
        "UPDATE due SET due_at=?, state='armed', version=?, owner_ref=COALESCE(?, owner_ref),"
        " binding_id=COALESCE(?, binding_id), binding_gen=COALESCE(?, binding_gen),"
        " fire_count=?, last_fired_at=?, payload_json=?, updated_at=? WHERE due_key=?",
        (due_at, version, owner_ref, binding_id, binding_gen,
         existing["fire_count"] if same_generation else 0,
         existing["last_fired_at"] if same_generation else None,
         json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), at, key))
    return _out(_row(conn, key))


def _armed(conn, kind, subject, due_at, now_ts):
    """(at, key, due_at, row) for an **armed** row, or four Nones. `push_back`/`advance` 的同一段。

    None 是"没有这条 / 它不在 armed"的诚实回答：被清掉的期限不能因为"有进展"就复活，
    已经判过的也不必再判 —— 只有 `arm()` 能把这两者带回来。
    """
    at = now() if now_ts is None else float(now_ts)
    key = due_key(kind, subject)
    due_at = _finite(due_at, "due_at")
    row = _row(conn, key)
    if row is None or row["state"] != "armed":
        return None, None, None, None
    return at, key, due_at, row


def push_back(conn, kind: str, subject: str, due_at: float, *, now_ts: float | None = None, payload=None):
    """Move an **armed** deadline later (real progress). Returns the row, or None if not armed.

    `payload` replaces the row's payload in the same step; leaving it out keeps what is there.

    None is the honest answer for both "no such row" and "not armed": a `cleared` deadline must not
    be revived by progress on a command that is no longer being watched, and a `fired` one has
    already had its judgement. Only `arm()` brings either back.
    """
    at, key, due_at, row = _armed(conn, kind, subject, due_at, now_ts)
    if row is None:
        return None
    version = int(row["version"]) + 1
    conn.execute("UPDATE due SET due_at=?, version=?, updated_at=?, payload_json=COALESCE(?, payload_json)"
                 " WHERE due_key=?",
                 (due_at, version, at,
                  None if payload is None else json.dumps(payload, ensure_ascii=False, sort_keys=True), key))
    return _out(_row(conn, key))


def clear(conn, kind: str, subject: str, *, expected_version: int | None = None,
          now_ts: float | None = None):
    """Retire one deadline (`cleared`). Returns the row, or None when there was nothing to clear."""
    at = now() if now_ts is None else float(now_ts)
    key = due_key(kind, subject)
    row = _row(conn, key)
    if row is None or row["state"] == "cleared":
        return None
    if expected_version is not None and int(row["version"]) != int(expected_version):
        return None                              # 有人动过这一行：这一版的结账不成立
    version = int(row["version"]) + 1
    conn.execute("UPDATE due SET state='cleared', version=?, updated_at=? WHERE due_key=?",
                 (version, at, key))
    return _out(_row(conn, key))


def fire(conn, kind: str, subject: str, *, expected_version: int, now_ts: float | None = None,
         payload: dict | None = None):
    """Record that one deadline's judgement ran. **Requires the version the caller acted on.**"""
    at = now() if now_ts is None else float(now_ts)
    key = due_key(kind, subject)
    if not isinstance(expected_version, int):
        raise DueRefused("invalid_version", "expected_version must be an int")
    row = _row(conn, key)
    if row is None or row["state"] != "armed" or int(row["version"]) != expected_version:
        return None
    version = expected_version + 1
    conn.execute(
        "UPDATE due SET state='fired', version=?, fire_count=fire_count+1, last_fired_at=?,"
        " updated_at=?, payload_json=COALESCE(?,payload_json) WHERE due_key=? AND version=?",
        (version, at, at, None if payload is None else json.dumps(payload, ensure_ascii=False, sort_keys=True),
         key, expected_version))
    return _out(_row(conn, key))


def tool_alert_version(fact):
    """Return the deadline and version named by a current-format tool alert."""
    if isinstance(fact, str) and fact.startswith('tool:tool_hang:'):
        key, _, version = fact[5:].rpartition('#')
        if version.isascii() and version.isdecimal():
            return key, version
    return None


def tool_call_of(row):
    """Reconstruct only a recorded native identity and check it against the storage key."""
    from lib.watchdog import ToolCall
    binding_id, generation = row['binding_id'], row['binding_gen']
    turn, native = row['payload'].get('turn_id'), row['payload'].get('native_id')
    if type(generation) is not int or any(not isinstance(value, str) or not value for value in (binding_id, turn, native)):
        raise DueRefused('invalid_key', 'tool deadline has no recorded native identity')
    call = ToolCall(binding_id, generation, turn, native)
    if tool_key(call) != row['due_key']:
        raise DueRefused('invalid_key', 'tool identity does not match its deadline')
    return call


def retire_tools(conn, binding, ts, *, turn=None):
    """Retire frontend monitoring for exact recorded calls, without claiming process exit."""
    rows = conn.execute("SELECT * FROM due WHERE kind='tool_hang' AND binding_id=? AND binding_gen=?"
                        " AND state IN ('armed','fired') AND json_valid(payload_json)", binding).fetchall()
    retired = 0
    for raw in rows:
        row = _out(raw)
        payload = row['payload']
        started = payload.get('tool_started')
        if (type(started) not in (int, float) or started > ts or not payload.get('turn_id')
                or (turn is not None and payload['turn_id'] != turn)):
            continue
        retired += bool(clear(conn, 'tool_hang', row['subject_ref'], expected_version=row['version'], now_ts=ts))
    return retired


def set_payload(conn, kind: str, subject: str, payload: dict, *, now_ts: float | None = None):
    """Replace one row's payload without touching its deadline, state, or version semantics.

    Only for annotations a caller must persist next to a row whose *time* is not changing — an idle
    segment's attempt keys after a round started. It still bumps `version`, because a reader that
    cached the row should notice it changed. Returns the row, or None when there is no such row.
    """
    at = now() if now_ts is None else float(now_ts)
    key = due_key(kind, subject)
    row = _row(conn, key)
    if row is None:
        return None
    version = int(row["version"]) + 1
    conn.execute("UPDATE due SET version=?, payload_json=?, updated_at=? WHERE due_key=?",
                 (version, json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), at, key))
    return _out(_row(conn, key))


def _finite(value, name):
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise DueRefused("invalid_due_at", "%s must be a number of epoch seconds" % name) from None
    if value != value or value in (float("inf"), float("-inf")):
        raise DueRefused("invalid_due_at", "%s must be finite" % name)
    return value


# --------------------------------------------------------------------------- batch

def arm_batch(conn, unit: str, due_at: float, *, owner_ref=None, payload=None,
              now_ts: float | None = None) -> dict:
    """Register or keep **one** batch deadline for one logical unit."""
    return arm(conn, "batch", unit, due_at, owner_ref=owner_ref, payload=payload, now_ts=now_ts)


#: How soon mail is looked at again while something may still take it.
BATCH_RETRY_SECONDS = 30.0


def watched_since(row):
    """When delivery began looking at this batch row, or None when someone else moved it since."""
    return row["payload"].get("since") if row["payload"].get("version") == row["version"] else None


def look_again(conn, row, due_at, *, since, now_ts):
    """Move a batch row to its next look. Any other write to the row ends the watch that `since` began."""
    return push_back(conn, "batch", row["subject_ref"], due_at, now_ts=now_ts,
                     payload={"since": since, "version": row["version"] + 1})


def look_sooner(conn, at: float, *, unit=None):
    """Something outside the mailbox changed: look at this unit's mail, or everyone's, within the usual retry time."""
    soon = at + BATCH_RETRY_SECONDS
    for row in list(armed_rows(conn, kinds=("batch",))):
        since = watched_since(row)
        if unit in (None, row["subject_ref"]) and row["due_at"] > soon and since is not None:
            look_again(conn, row, soon, since=since, now_ts=at)


def clear_batch(conn, unit: str, *, expected_version: int | None = None,
                now_ts: float | None = None):
    """Retire one unit's batch deadline — what a delivered-and-settled round leaves behind.

    `expected_version` 见 `clear`：回执要说明"我清的是我读到的那一版"，否则帧写出之后新到的那封信
    会被一起清掉。
    """
    return clear(conn, "batch", unit, expected_version=expected_version, now_ts=now_ts)


# --------------------------------------------------------------------------- tool deadlines

def tool_key(call) -> str:
    """`tool_hang:<binding>:<turn>:<call>` — one per native attempt."""
    return due_key("tool_hang", ':'.join(quote(value, safe='') for value in
                                          (call.binding_id, call.turn_id, call.native_id)))


def arm_tool(conn, call, due_at: float, *, progress_revision: int = 0, owner_ref=None,
             observation=None, now_ts: float | None = None) -> dict:
    """Arm a tool deadline whose payload carries the progress revision the caller has seen."""
    if not isinstance(progress_revision, int) or progress_revision < 0:
        raise DueRefused("invalid_progress", "progress_revision must be a non-negative int")
    # The binding and its generation are written on the row as well as in the key: a native call id
    # is only unique **within one binding generation**, so a row whose generation no longer matches
    # the connection must not be fired against that connection's call of the same name.
    return arm(conn, "tool_hang", tool_key(call).split(':', 1)[1],
               due_at, owner_ref=owner_ref,
               payload={**(observation or {}), "progress_revision": progress_revision,
                        "turn_id": call.turn_id, "native_id": call.native_id},
               binding_id=call.binding_id, binding_gen=int(call.generation), now_ts=now_ts)


def advance_tool(conn, row, due_at, *, progress_revision, now_ts=None):
    """Record real progress and start a fresh alert segment on the same deadline."""
    if row['state'] not in ('armed', 'fired'):
        return None
    at = now() if now_ts is None else float(now_ts)
    payload = {k: v for k, v in row['payload'].items() if k not in ('quiet_since', 'quiet_cpu')}
    payload['progress_revision'] = progress_revision
    conn.execute("UPDATE due SET due_at=?, state='armed', version=version+1, fire_count=0, payload_json=?, updated_at=?"
                 " WHERE due_key=?", (_finite(due_at, "due_at"), json.dumps(payload, ensure_ascii=False, sort_keys=True),
                                       at, row['due_key']))
    return get(conn, row['due_key'])


def turn_moved(conn, binding, at, *, own=None, now_ts=None):
    """The host did something else, so it is not stuck on the commands it still has running."""
    for raw in conn.execute("SELECT * FROM due WHERE state IN ('armed','fired') AND +kind='tool_hang'"
                            " AND binding_id=? AND binding_gen=?", binding).fetchall():
        row = _out(raw)
        if row['due_key'] != own and row['payload'].get('process_birth'):
            advance_tool(conn, row, at + TOOL_LOOK_SECONDS, now_ts=now_ts,
                         progress_revision=row['payload'].get('progress_revision', 0))


def settle_tool_deadline(conn, *, call, due_version: int, observation,
                         now_ts: float | None = None, notify) -> dict:
    """Settle one expired tool deadline in this transaction.

    `due_version` was read before the process was sampled: progress that arrived since then makes the sample
    stale. Only a process tree seen idle counts as a stall; anything else is looked at again later, against
    the sample kept here. The first stall calls `notify(conn, row)`, and later ones only count.
    """
    at = now() if now_ts is None else float(now_ts)
    subject = tool_key(call).split(":", 1)[1]
    row = get(conn, tool_key(call))
    if row is None or row["state"] != "armed":
        return {"decision": "not_due"}
    if row["version"] != due_version:
        return {"decision": "stale"}
    if observation is None or observation.call != call or observation.process_tree_idle is not True:
        if observation is not None and observation.sample:
            set_payload(conn, "tool_hang", subject, {**row["payload"], **observation.sample}, now_ts=at)
        push_back(conn, "tool_hang", subject, at + TOOL_LOOK_SECONDS, now_ts=at)
        return {"decision": "unknown"}
    first, payload = not row["fire_count"], None
    if first:
        payload = {k: v for k, v in row["payload"].items() if k not in ("tool_pid", "tool_birth", "quiet_cpu")}
        if observation.process_tree_root:
            payload["tool_pid"], payload["tool_birth"] = observation.process_tree_root
    fired = fire(conn, "tool_hang", subject, expected_version=due_version, now_ts=at, payload=payload)
    return {"decision": "notify" if first else "already_notified",
            "letter_id": notify(conn, fired) if first else None}


def batch_units_for(recipients, *, touched=None) -> list:
    """The logical units that need a `due(batch)` after one letter that wakes, in the caller's order."""
    units, seen = [], set()
    for r in recipients or ():
        if not isinstance(r, dict):
            continue
        if (r.get("category") or "to") == "cc":
            continue
        box = r.get("box")
        if not isinstance(box, str) or not box:
            continue
        if touched is not None and box not in touched:
            continue
        unit = r.get("logical_address") or box
        if not isinstance(unit, str) or not unit or unit in seen:
            continue
        seen.add(unit)
        units.append(unit)
    return units


def arm_batch_for_recipients(conn, recipients, *, touched=None,
                             now_ts: float | None = None, owner_ref=None) -> list:
    """`batch_units_for` + `arm_batch`, in one call."""
    at = now() if now_ts is None else float(now_ts)
    units = batch_units_for(recipients, touched=touched)
    return [arm_batch(conn, unit, at, owner_ref=owner_ref, now_ts=at) for unit in units]
