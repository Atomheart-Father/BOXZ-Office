"""The one entry an idle scheduler calls: "these came due, what does delivery do about them"."""
from __future__ import annotations

import hashlib
import json
import os

from delivery import due as due_mod
from delivery import coord
from delivery.selection import nothing_to_send

#: How many rows one pass takes. A backlog is worked oldest-first across passes rather than in one
#: unbounded transaction: each row commits separately, and a long pass is a long period during which
#: a row can move under someone else.
DEFAULT_LIMIT = 64


def quota_bindings(conn, binding_id, generation):
    """Active bindings for the same actual native session, including its position addresses."""
    row = conn.execute("SELECT host_session_ref FROM bindings WHERE binding_id=? AND generation=?"
                       " AND state='active' AND revoked_at IS NULL", (binding_id, generation)).fetchone()
    if row is None:
        return []
    if not row["host_session_ref"]:
        return [(binding_id, generation)]
    return [(r["binding_id"], r["generation"]) for r in conn.execute(
        "SELECT binding_id,generation FROM bindings WHERE host_session_ref=? AND state='active' AND revoked_at IS NULL",
        (row["host_session_ref"],))]


def quota_state(conn, binding_id, generation):
    """Whether mail must not wake the actual session: it ran out of quota, or someone paused it."""
    if binding_id is None or generation is None:
        return {"blocked": False}
    observed, paused = [], False
    for peer in quota_bindings(conn, binding_id, int(generation)):
        rows = dict(conn.execute("SELECT key,value_json FROM binding_state WHERE binding_id=? AND generation=?"
                                 " AND key IN ('quota','paused')", peer).fetchall())
        paused = paused or "paused" in rows
        try:
            state = json.loads(rows.get("quota", "{}"))
        except (TypeError, ValueError):
            continue
        if isinstance(state, dict) and state.get("blocked") is True:
            observed.append(state.get("observed_at"))
    timestamps = [float(t) for t in observed if type(t) in (int, float)]
    return {"blocked": paused or bool(observed), "observed_at": max(timestamps) if timestamps else None,
            **({"paused": True} if paused else {})}


def quota_blocked(conn, binding_id, generation) -> bool:
    return quota_state(conn, binding_id, generation)["blocked"]


class Handler:
    """A due kind's domain judgement, split so no host call happens under the write lock.

    Subclasses override `gather` and `apply`. The base `gather` answers None (a kind whose decision
    needs no outside fact), and `apply` must not be called with facts from a different reading.
    """

    def eligible(self, row):
        """Whether a persisted row has the evidence needed to schedule this handler."""
        return True

    def gather(self, row, at, store):
        """Facts for this row, read outside any write transaction. May do native/Core reads."""
        return None

    def apply(self, conn, row, facts, at):
        """Decide and write through `conn`. Returns a dict with `decision` and optional `action`."""
        raise NotImplementedError


def drain(store, handlers, *, now_ts: float | None = None, limit: int = DEFAULT_LIMIT, rows=None) -> dict:
    """Settle the rows that are due **right now**, one transaction each; return post-commit actions."""
    at = due_mod.now() if now_ts is None else float(now_ts)
    out = {"handled": [], "actions": [], "failed": []}
    if not handlers:
        return out
    if rows is None:
        with store.transaction(read_only=True) as conn:
            rows = due_mod.due_rows(conn, at, kinds=handlers)
    # Gather and apply use the same selected versions, including when the scheduler provides them.
    for row in rows[:max(1, int(limit))]:
        handler = handlers[row["kind"]]
        try:
            facts = handler.gather(row, at, store)
        except Exception as exc:                      # noqa: BLE001
            # A host read that failed is not a decision. The row keeps its deadline and this pass
            # says why; nothing was written.
            out["failed"].append((row["due_key"], "gather: %s: %s" % (type(exc).__name__, exc)))
            continue
        answer = _apply_one(store, handler, row, facts, at, out)
        if answer is not None and answer.get("action") is not None:
            out["actions"].append(answer["action"])
    return out


def _apply_one(store, handler, row, facts, at, out):
    """One row, one transaction: apply, record the post-version, and roll the row back on failure."""
    try:
        with store.transaction() as conn:
            answer = handler.apply(conn, row, facts, at)
            if not isinstance(answer, dict):
                raise TypeError("handler returned %r" % (type(answer).__name__,))
            after = due_mod.get(conn, row["due_key"])
        if answer.get("decision") != "stale":
            out["handled"].append({"due_key": row["due_key"], "kind": row["kind"],
                                   "decision": answer.get("decision"),
                                   "version": (after or {}).get("version")})
        return answer
    except Exception as exc:                          # noqa: BLE001
        # The handler's writes rolled back with it, so the row is still due and will be asked again.
        out["failed"].append((row["due_key"], "%s: %s" % (type(exc).__name__, exc)))
        return None


# --------------------------------------------------------------------------- handlers

def _process_status(pid, expected):
    from delivery.process_observer import birth
    if type(pid) is not int or not expected:
        return 'unknown'
    observed = birth(pid)
    if observed:
        return 'alive' if observed == expected else 'dead'
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return 'dead'
    except (PermissionError, OSError):
        pass
    return 'unknown'


def fired_tool_alerts(conn, box, *, round_token=None):
    """Current, unaccepted tool alerts in one box; caller owns the read transaction."""
    from lib.mail import SYSTEM_MAIL_SENDER
    fact = "CASE WHEN json_valid(l.meta_json) THEN json_extract(l.meta_json,'$.fact_key') END"
    system = "CASE WHEN json_valid(l.meta_json) THEN json_extract(l.meta_json,'$.system') END"
    if round_token is None:
        rows = conn.execute(
            "SELECT DISTINCT d.* FROM due d INDEXED BY due_state_due_at CROSS JOIN letters l INDEXED BY ix_letters_system_fact "
            "CROSS JOIN letter_states s WHERE d.state='fired' AND d.kind='tool_hang' "
            "AND l.from_actor=? AND " + fact + "='tool:' || d.due_key || '#' || d.version "
            "AND " + system + "='tool.due' AND s.letter_id=l.letter_id AND s.box=? "
            "AND s.state='delivered' AND s.accepted_at IS NULL", (SYSTEM_MAIL_SENDER, box)).fetchall()
        return [due_mod._out(row) for row in rows]
    refs = conn.execute(
        "SELECT " + fact + " FROM round_ref rr INDEXED BY sqlite_autoindex_round_ref_1 CROSS JOIN letters l CROSS JOIN letter_states s "
        "WHERE rr.token=? AND rr.box=? AND l.letter_id=rr.ref AND l.from_actor=? "
        "AND " + system + "='tool.due' AND s.letter_id=l.letter_id AND s.box=rr.box "
        "AND s.state='delivered' AND s.accepted_at IS NULL", (round_token, box, SYSTEM_MAIL_SENDER)).fetchall()
    rows = {}
    for (value,) in refs:
        identity = due_mod.tool_alert_version(value)
        if identity:
            key, version = identity
            row = due_mod.get(conn, key)
            if row and row['kind'] == 'tool_hang' and row['state'] == 'fired' and str(row['version']) == version:
                rows[key] = row
    return list(rows.values())


def dead_tool_alerts(rows):
    """Observe exact process identities outside a transaction, once per distinct identity."""
    observed, dead = {}, []
    for row in rows:
        payload = row['payload']
        identities = ((payload.get('process_pid'), payload.get('process_birth')),
                      (payload.get('tool_pid'), payload.get('tool_birth')))
        for identity in identities:
            pid, birth = identity
            if type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth:
                continue
            if identity not in observed:
                observed[identity] = _process_status(pid, birth)
            if observed[identity] == 'dead':
                dead.append(row)
                break
    return dead


def retire_dead_tool_alerts(conn, rows, at=None):
    """CAS-retire observed dead alerts inside the caller's existing write transaction."""
    retired = 0
    for row in rows:
        current = due_mod.get(conn, row['due_key'])
        if (current and current['state'] == 'fired' and current['version'] == row['version']
                and current['binding_id'] == row['binding_id'] and current['binding_gen'] == row['binding_gen']
                and current['payload'] == row['payload']):
            retired += bool(due_mod.clear(conn, row['kind'], row['subject_ref'],
                                          expected_version=row['version'], now_ts=at))
    return retired


class IdleWorkHandler(Handler):
    def __init__(self, core):
        self.core = core

    def gather(self, row, at, store):
        with store.transaction(read_only=True) as conn:
            data = self.core._monitor_state(conn, (row['binding_id'], row['binding_gen']))
        return _process_status(data.get('process_pid'), data.get('process_birth'))

    def apply(self, conn, row, facts, at):
        current = due_mod.get(conn, row['due_key'])
        if not current or current['state'] != 'armed' or current['version'] != row['version']:
            return {'decision': 'stale'}
        active = conn.execute("SELECT actor FROM bindings WHERE binding_id=? AND generation=? AND state='active' AND revoked_at IS NULL",
                              (row['binding_id'], row['binding_gen'])).fetchone()
        if not active or facts == 'dead':
            due_mod.clear(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
            return {'decision': 'retired'}
        if facts != 'alive':
            payload = dict(current['payload'])
            attempts = min(int(payload.get('unknown_checks', 0)) + 1, 5)
            payload['unknown_checks'] = attempts
            due_mod.set_payload(conn, 'idle_work', row['subject_ref'], payload, now_ts=at)
            due_mod.push_back(conn, 'idle_work', row['subject_ref'], at + min(300 * 2 ** (attempts - 1), 3600), now_ts=at)
            return {'decision': 'unknown'}
        return self.core._monitor_idle_due(conn, row, active['actor'], at)


class ToolHandler(Handler):
    """A tool deadline: re-read the native call outside the lock, then settle inside the row's txn."""

    def __init__(self, *, observe=None, notify):
        self.observe = observe
        self.notify = notify

    def eligible(self, row):
        return self.observe is not None or bool(row['payload'].get('process_birth'))

    def gather(self, row, at, store):
        try:
            call = due_mod.tool_call_of(row)
        except due_mod.DueRefused:
            return (None, None, 'unknown')
        payload = row['payload']
        status = _process_status(payload.get('process_pid'), payload.get('process_birth'))
        observation = None
        if status != 'dead':
            observation = self.observe(call) if self.observe is not None else self._observe_process(store, row, call)
        return call, observation, status

    def _observe_process(self, store, row, call):
        from delivery.process_observer import observe

        payload = row['payload']
        pid = payload.get('process_pid')
        if type(pid) is not int or not payload.get('process_birth'):
            return None
        with store.transaction(read_only=True) as conn:
            binding = conn.execute(
                "SELECT b.host_session_ref FROM due d JOIN bindings b ON b.binding_id=d.binding_id"
                " AND b.generation=d.binding_gen WHERE d.due_key=? AND d.version=? AND d.state='armed'"
                " AND b.state='active' AND b.revoked_at IS NULL", (row['due_key'], row['version'])).fetchone()
            if not binding or not binding[0]:
                return None
            calls = conn.execute(
                "SELECT d.due_key, b.host_session_ref FROM due d"
                " JOIN bindings b ON b.binding_id=d.binding_id AND b.generation=d.binding_gen"
                " WHERE d.kind='tool_hang' AND d.state IN ('armed','fired') AND b.state='active' AND b.revoked_at IS NULL"
                " AND json_valid(d.payload_json) AND json_extract(d.payload_json,'$.process_pid')=?"
                " ORDER BY json_extract(d.payload_json,'$.tool_started'), d.due_key", (pid,)).fetchall()
        # A session's oldest call speaks for all of them. Sessions sharing a process cannot be told apart.
        if calls[0]["due_key"] == row["due_key"] and all(c["host_session_ref"] == binding[0] for c in calls):
            return observe(call, payload)

    def apply(self, conn, row, facts, at):
        call, observation, status = facts
        active = conn.execute("SELECT 1 FROM bindings WHERE binding_id=? AND generation=? AND state='active' AND revoked_at IS NULL",
                              (row['binding_id'], row['binding_gen'])).fetchone()
        if call is None or not active or status == 'dead':
            current = due_mod.get(conn, row['due_key'])
            if not current or current['state'] != 'armed' or current['version'] != row['version']:
                return {'decision': 'stale'}
            due_mod.clear(conn, row['kind'], row['subject_ref'], expected_version=row['version'], now_ts=at)
            return {'decision': 'retired'}
        return due_mod.settle_tool_deadline(
            conn, call=call, due_version=row["version"], observation=observation,
            now_ts=at, notify=self.notify)


class WaitDeadlineHandler(Handler):
    """「继续等到 X」到期：段、owner、due 版本的最终判断**全部在这一个写事务里**。"""

    def __init__(self, *, core):
        self.core = core

    def apply(self, conn, row, facts, at):
        work_ref = row["subject_ref"]
        key = due_mod.due_key("wait_deadline", work_ref)
        cur = due_mod.get(conn, key)
        if cur is None or int(cur["version"]) != int(row["version"]):
            return {"decision": "superseded", "work_ref": work_ref}
        w = conn.execute(
            "SELECT state, waiting_json, project_ref, assignee_ref AS assignee, created_by, reviewer_ref"
            " FROM work WHERE work_ref=?",
            (work_ref,)).fetchone()
        try:
            waiting = json.loads(w["waiting_json"]) if (w is not None and w["waiting_json"]) else None
        except ValueError:
            waiting = None
        same = (w is not None and w["state"] == "Active" and isinstance(waiting, dict)
                and waiting.get("key") == (row["payload"] or {}).get("fact"))
        if not same:
            due_mod.clear(conn, "wait_deadline", work_ref, now_ts=at)
            return {"decision": "moot", "work_ref": work_ref}
        target, managed = coord.responsible(self.core, conn, w)
        if target is None:
            due_mod.clear(conn, "wait_deadline", work_ref, now_ts=at)
            return {"decision": "moot", "work_ref": work_ref}
        fact = (row["payload"] or {}).get("fact")
        if not managed and any(n["kind"] == "work.blocked" and coord.is_unmanaged(n["fact"])
                               and n["box"] == target for n in coord.wait_notices(self.core, conn, fact)):
            due_mod.fire(conn, "wait_deadline", work_ref, expected_version=row["version"], now_ts=at)
            return {"decision": "already_supervised", "work_ref": work_ref}
        escalate = "%s:escalated" % fact
        sent = self.core.notice_letter(
            "work_still_blocked" if managed else "work_still_blocked_unmanaged", [target], {"work_ref": work_ref},
            letter_id="waitup-" + hashlib.sha256(escalate.encode("utf-8")).hexdigest()[:16],
            kind="work.blocked", fact_key=escalate + coord.STANDS_IN * (not managed), work_ref=work_ref, conn=conn, now_ts=at)
        fired = due_mod.fire(conn, "wait_deadline", work_ref,
                             expected_version=row["version"], now_ts=at)
        return {"decision": "escalated", "work_ref": work_ref,
                "letter": sent.get("letter_id"), "fired": fired is not None}


class BatchHandler(Handler):
    """A unit's batch deadline: find the current legal readers, then start its round inside."""

    #: How often mail is looked at once nothing but an event can change anything. Each such event moves the row
    #: itself: a new letter, quota back, pause lifted, a session joined, a round released, someone out of reach.
    SLOW_SECONDS = 300.0

    def __init__(self, *, consumers, begin_round, can_wait=None, warn=None, watch=None,
                 retry_seconds: float = due_mod.BATCH_RETRY_SECONDS):
        self.consumers = consumers
        self.begin_round = begin_round
        self.can_wait = can_wait
        self.warn = warn
        self.watch = watch      # How long mail is watched closely, so that the alert about it is on time.
        self.retry_seconds = retry_seconds

    def _look_again(self, conn, row, at):
        """Queue the next look: soon while the mail is watched closely, then less often."""
        since = due_mod.watched_since(row)
        since = at if since is None else since
        close = self.watch is None or at - since < self.watch(conn)
        return due_mod.look_again(conn, row, at + (self.retry_seconds if close else self.SLOW_SECONDS),
                                  since=since, now_ts=at)

    def gather(self, row, at, store):
        unit = row["subject_ref"]
        with store.transaction(read_only=True) as conn:
            consumers = list(self.consumers(conn, unit))
            alerts = fired_tool_alerts(conn, unit) if consumers else []
        return {"unit": unit, "consumers": consumers, "dead_alerts": dead_tool_alerts(alerts)}

    def apply(self, conn, row, facts, at):
        current = due_mod.get(conn, row["due_key"])
        if not current or current["state"] != "armed" or current["version"] != row["version"]:
            return {"decision": "stale"}
        if not facts["consumers"]:
            if self.can_wait is not None and not self.can_wait(conn, facts["unit"]):
                # Keep the letter readable and stop scheduling an address that has been retired.
                cleared = due_mod.clear_batch(conn, facts["unit"], expected_version=row["version"], now_ts=at)
                return {"decision": "manual", "version": cleared["version"]}
            # A position's mail waits for a holder: keep the row queued and send to nobody.
            if self.warn is not None:
                self.warn(conn, facts["unit"], at, "vacant")
            moved = self._look_again(conn, current, at)
            return {"decision": "no_incumbent", "version": (moved or {}).get("version")}
        retire_dead_tool_alerts(conn, facts.get("dead_alerts", ()), at)
        started = self.begin_round(conn, row, facts["consumers"])
        plan = started if isinstance(started, dict) else {}
        reason = plan.get("reason")
        if reason in ("quota_blocked", "paused", "checks_own_mail") and self.warn is not None:
            self.warn(conn, facts["unit"], at, reason)
        if reason == "manual" or nothing_to_send(plan):
            cleared = due_mod.clear_batch(conn, facts["unit"], expected_version=row["version"], now_ts=at)
            return {"decision": reason, "version": (cleared or {}).get("version")}
        hold_until = plan.get("hold_until")
        # Pushed back, not cleared: the host builds the round after this commit and may crash first.
        # Asking again is harmless, because refs already active are not selected.
        moved = (due_mod.push_back(conn, "batch", facts["unit"], hold_until, now_ts=at)
                 if hold_until is not None and hold_until > at else self._look_again(conn, current, at))
        # 这一轮冻结的全部 ref，顺序由供给方给（`officed.begin_round` = `deliver + carry`，正是
        # `round_ref` 的 INSERT 顺序）。这里**不再拆拼一次**：两处各自形成就会一处放宽、一处没改。
        refs = list(plan.get("refs") or ())
        if not refs:
            # 这一轮没有被冻结的信（例如这段时间里它们已经被别人拉进别的轮）。**不发帧**：
            # 一帧没有正文的 `batch_round` 宿主无法执行，而"没人能执行的帧"与"已经投递过"
            # 长得一模一样。行照上面推回去、仍是 armed，下一拍再问一次。
            return {"decision": "no_refs", "version": (moved or {}).get("version")}
        # 正文在这里写（同一个事务、同一份冻结的 refs）：投递层是它唯一的作者，宿主只负责送。
        from delivery import round as round_mod
        locale = plan.get("locale", "zh")
        text = round_mod.batch_text(conn, facts["unit"], refs, locale=locale)
        return {"decision": "round_pending", "version": (moved or {}).get("version"),
                "text": text,
                "action": {"kind": "batch_round", "unit": facts["unit"], "text": text,
                           "refs": refs, "due_key": row["due_key"], "locale": locale,
                           # **推后之后**的那一版：这才是"这一帧写出来时行是什么样"。用 `apply`
                           # 之前读到的版本会立刻差一版（`push_back` 自己就把版本 +1 了），
                           # 于是每一帧的回执都 CAS 失败——那比不 CAS 更糟。
                           "due_version": (moved or {}).get("version")}}
