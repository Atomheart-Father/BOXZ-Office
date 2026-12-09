"""一处阻塞，在阻塞事实的事务里，变成负责经理的一封信。"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from delivery import due as due_mod
from delivery.round import MESSAGES
from lib.work_runnable import WORK_DONE


def block_facts(conn, work_ref):
    """从 Work 和等待关系读取当前阻塞事实。"""
    w = conn.execute("SELECT * FROM work WHERE work_ref=?", (work_ref,)).fetchone()
    if w is None:
        return None
    try:
        waiting = json.loads(w["waiting_json"]) if w["waiting_json"] else None
    except ValueError:
        waiting = None
    breakers = []
    for t in conn.execute(
            "SELECT t.work_ref AS tref, t.assignee_ref AS tassignee, t.objective AS tobj,"
            "       t.state AS tstate"
            "  FROM work_relations w JOIN work t ON t.work_ref = w.target_work_ref"
            "  WHERE w.work_ref=? AND w.relation='waits_for' AND w.removed_at IS NULL"
            "  ORDER BY t.work_ref",
            (work_ref,)).fetchall():
        if t["tstate"] == WORK_DONE:
            continue                     # 已交付的前置解不了也不卡这个阻塞
        breakers.append({"work_ref": t["tref"], "assignee": t["tassignee"],
                         "objective": t["tobj"], "state": t["tstate"]})
    return {"work_ref": work_ref, "project_ref": w["project_ref"], "assignee": w["assignee_ref"],
            "created_by": w["created_by"], "reviewer_ref": w["reviewer_ref"],
            "state": w["state"], "objective": (w["objective"] or "").strip(),
            "version": int(w["version"] or 0),
            "waiting": waiting if isinstance(waiting, dict) else None,
            "breakers": breakers}


def supervision_route(core, conn, project_ref, *, operator=None):
    managers = list(core._project_managers(conn, project_ref))
    if managers:
        return managers, False
    operator = core._delivery_alert_operator(operator)
    if operator:
        return [operator], True
    owner = conn.execute("SELECT owner_ref FROM projects WHERE project_ref=?", (project_ref,)).fetchone()
    return ([owner[0]] if owner else []), True


def is_unmanaged(need):
    """Whether a `work.blocked` letter went out because nobody manages the project."""
    return need in {text["work_blocked_unmanaged"]["need"] for text in MESSAGES.values()}


def wait_key(work_ref, version):
    return f"work-wait:{work_ref}:{version}"


def block_key(fact):
    return ":".join(fact.split(":", 3)[:3]) if isinstance(fact, str) else None


def wait_notices(core, conn, key):
    # The exact fact and its descendants share the existing indexed system-letter key.
    fact = "CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.fact_key') END"
    sender = core.SYSTEM_MAIL_SENDER
    return conn.execute(
        "SELECT s.letter_id,s.box,l.need,json_extract(l.meta_json,'$.system') AS kind FROM ("
        f" SELECT letter_id,need,meta_json FROM letters WHERE from_actor=? AND {fact}=?"
        f" UNION ALL SELECT letter_id,need,meta_json FROM letters WHERE from_actor=? AND {fact}>=? AND {fact}<?"
        " ) l JOIN letter_states s USING(letter_id) WHERE s.state_reason IS NOT 'obsolete'",
        (sender, key, sender, key + ":", key + ";")).fetchall()


def notify_blocked(core, conn, work_ref, *, was_waiting, now_ts=None):
    """一处阻塞 → 负责经理收唯一一封统筹信。**在调用方的事务里写**，不自己开、不提交。

    `was_waiting`＝这次声明之前是否已在等待；返回 `{sent, reason}`（没发时给原因，不静默）。
    幂等三道闸：调用方的 `act_key`、这里的段内跃迁判据、以及 `fact_key` 让同一事实只落一封。
    """
    facts = block_facts(conn, work_ref)
    if facts is None or not facts["waiting"]:
        return {"sent": None, "reason": "not_waiting"}
    if was_waiting:
        # 同一段内改口：段首键是第一次声明时写下的那个，这里**不重写** —— 重写等于给
        # 每次改口换段身份，"还是这个段吗"就永远答不上来。
        return {"sent": None, "reason": "same_block"}
    # The wait keeps its key on the row even when no letter goes out: respond and the deadline both compare it.
    fact = wait_key(work_ref, facts["version"])
    stamped = dict(facts["waiting"])
    stamped["key"] = fact
    conn.execute("UPDATE work SET waiting_json=? WHERE work_ref=?",
                 (json.dumps(stamped, ensure_ascii=False), work_ref))
    boxes, fallback = supervision_route(core, conn, facts["project_ref"], operator=core._request_user())
    if not boxes:
        return {"sent": None, "reason": "no_manager"}
    boxes = _other_supervisors(core, conn, facts["assignee"], block_owners(core, conn, facts, boxes))
    if not boxes:
        return {"sent": None, "reason": "declarer_is_manager"}
    return {"sent": _send_blocked(core, conn, facts, fact, boxes, fallback, now_ts), "fact_key": fact}


def _held_by(core, conn, refs, boxes):
    people = {who for ref in refs if ref for who in (ref, *core._live_holders(conn, ref))}
    return [box for box in boxes if not people.isdisjoint({box, *core._live_holders(conn, box)})]


def block_owners(core, conn, work, boxes):
    """Managers who created or review the Work; every manager if none did."""
    return _held_by(core, conn, (work["created_by"], work["reviewer_ref"]), boxes) or boxes


def _other_supervisors(core, conn, assignee, boxes):
    declarers = _held_by(core, conn, (assignee,), boxes)
    return [box for box in boxes if box not in declarers]


def current_blocked_notices(core, conn, work, key):
    boxes, fallback = supervision_route(core, conn, work["project_ref"], operator=core._request_user())
    recipients = set(_other_supervisors(core, conn, work["assignee_ref"], boxes))
    by_letter = {}
    for notice in wait_notices(core, conn, key):
        if (notice["kind"] == "work.blocked" and notice["box"] in recipients
                and is_unmanaged(notice["need"]) == fallback):
            by_letter.setdefault(notice["letter_id"], []).append(notice["box"])
    return [{"letter_id": letter_id, "recipients": sorted(boxes), "kind": "work.blocked"}
            for letter_id, boxes in sorted(by_letter.items())]


def _send_blocked(core, conn, facts, fact, boxes, fallback, now_ts):
    work_ref = facts["work_ref"]
    waiting = facts["waiting"]
    on = waiting.get("on")
    on = on.strip() if isinstance(on, str) else ""
    breakers = ", ".join("%s (%s, %s)" % (b["assignee"] or "-", b["work_ref"], b["state"]) for b in facts["breakers"])
    return core.notice_letter(
        "work_blocked_unmanaged" if fallback else "work_blocked", boxes,
        {"work_ref": work_ref, "project_ref": facts["project_ref"], "assignee": facts["assignee"],
         "objective": facts["objective"] or "-", "reason": (waiting.get("reason") or "").strip() or "-",
         "on": on or "-", "who": breakers or on or "-"},
        letter_id="wait-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16],
        kind="work.blocked", fact_key=fact, work_ref=work_ref, conn=conn, now_ts=now_ts)


def reroute_blocked(core, conn, project_ref, now_ts):
    from lib.work_periodic import retarget_pending
    retarget_pending(core, conn, time.time() if now_ts is None else now_ts, project=project_ref)
    boxes, fallback = supervision_route(core, conn, project_ref, operator=core._request_user())
    for row in conn.execute(
            "SELECT work_ref, assignee_ref, created_by, reviewer_ref, json_extract(waiting_json,'$.key') AS wait_key FROM work"
            " WHERE project_ref=? AND state='Active' AND json_valid(waiting_json)"
            " AND json_type(waiting_json,'$.key')='text'", (project_ref,)).fetchall():
        key = row["wait_key"]
        desired = set(_other_supervisors(core, conn, row["assignee_ref"], block_owners(core, conn, row, boxes)))
        notices = wait_notices(core, conn, key)
        covered = set()
        delegated = any(n["kind"] == "work.delegated" for n in notices)
        for n in notices:
            if n["kind"] != "work.blocked":
                continue
            if not delegated and n["box"] in desired and is_unmanaged(n["need"]) == fallback:
                covered.add(n["box"])
            else:
                conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                             " WHERE letter_id=? AND box=?", (n["letter_id"], n["box"]))
        if not delegated and (missing := sorted(desired - covered)):
            facts = block_facts(conn, row["work_ref"])
            _send_blocked(core, conn, facts, f"{key}:route:{uuid.uuid4().hex}", missing, fallback, now_ts)


def notify_delegated(core, conn, actor, facts, *, now_ts=None, handover=None):
    """Use the same wait handoff for an explicit delegation or a change of assignee."""
    waiting = facts["waiting"] or {}
    wait_key = waiting.get("key")
    who, work_ref = facts["assignee"], facts["work_ref"]
    if not isinstance(wait_key, str) or not who or (handover is None and who == actor):
        return None
    assignment = conn.execute(
        "SELECT version_after FROM work_events WHERE work_ref=? AND op='work.assign'"
        " AND json_extract(payload_json,'$.from') IS NOT json_extract(payload_json,'$.to')"
        " ORDER BY seq DESC LIMIT 1", (work_ref,)).fetchone()
    fact = wait_key + ":delegated"
    wait_version = wait_key.rsplit(":", 1)[-1]
    if assignment and wait_version.isdecimal() and assignment[0] > int(wait_version):
        fact += ":%d" % assignment[0]
    if handover is not None:
        fact += ":handover:%s" % handover
    return core.notice_letter(
        "work_delegated" if handover is None else "work_delegated_handover", [who],
        {"actor": actor, "work_ref": work_ref, "reason": (waiting.get("reason") or "-").strip(),
         "on": (waiting.get("on") or "-").strip()},
        letter_id="deleg-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16], kind="work.delegated",
        fact_key=fact, work_ref=work_ref, conn=conn, now_ts=now_ts)


def delegated_waits(conn, position, system_sender):
    """Active waiting Works assigned to `position` whose current wait segment was delegated."""
    rows = conn.execute(
        "SELECT DISTINCT w.work_ref, w.assignee_ref, w.waiting_json"
        " FROM work w JOIN letters l ON l.from_actor=? AND json_valid(l.meta_json)"
        "  AND json_extract(l.meta_json,'$.system')='work.delegated'"
        "  AND json_extract(l.meta_json,'$.work_ref')=w.work_ref"
        " JOIN letter_states s ON s.letter_id=l.letter_id AND s.box=w.assignee_ref"
        "  AND s.state_reason IS NOT 'obsolete'"
        " WHERE w.state='Active' AND w.assignee_ref=?"
        "  AND w.waiting_json IS NOT NULL AND w.waiting_json<>'' AND json_valid(w.waiting_json)"
        "  AND json_extract(w.waiting_json,'$.key') IS NOT NULL"
        "  AND (json_extract(l.meta_json,'$.fact_key')=json_extract(w.waiting_json,'$.key')||':delegated'"
        "       OR instr(json_extract(l.meta_json,'$.fact_key'),"
        "                json_extract(w.waiting_json,'$.key')||':delegated:')=1)"
        " ORDER BY w.created_at, w.work_ref",
        (system_sender, position)).fetchall()
    return [{"work_ref": r["work_ref"], "assignee": r["assignee_ref"],
             "waiting": json.loads(r["waiting_json"])} for r in rows]


def respond(core, conn, actor, *, letter_id, choice, reason=None, deadline=None, now_ts=None):
    """`coord.respond` 的行为本体：从 `work.blocked` 通知回到同一个等待段。"""
    at = float(now_ts) if now_ts is not None else time.time()
    row = conn.execute("SELECT meta_json FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
    if row is None:
        return {"refused": "no_letter"}
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except ValueError:
        meta = {}
    fact = meta.get("fact_key") if isinstance(meta, dict) else None
    if not isinstance(fact, str) or meta.get("system") != "work.blocked":
        return {"refused": "not_a_blocking_letter"}
    fact = block_key(fact)
    parts = fact.split(":")
    if len(parts) != 3 or parts[0] != "work-wait":
        return {"refused": "not_a_blocking_letter"}
    work_ref = parts[1]
    facts = block_facts(conn, work_ref)
    if facts is None:
        return {"refused": "stale_block"}
    if not core._can_manage_project(conn, actor, facts["project_ref"]):
        return {"refused": "not_project_manager"}
    waiting = facts["waiting"] or {}
    if facts["state"] != "Active" or waiting.get("key") != fact:
        return {"refused": "stale_block"}
    if choice not in ("handle", "delegate", "wait"):
        return {"refused": "bad_choice"}
    who = facts["assignee"]
    if choice == "delegate" and not (isinstance(who, str) and who.strip() and who != actor):
        return {"refused": "no_delegate_target"}      # 没有可委派的责任人（零写入）
    if choice != "wait":
        cleared = due_mod.clear(conn, "wait_deadline", work_ref, now_ts=at)
        out = {"decision": choice, "work_ref": work_ref, "cleared_deadline": bool(cleared)}
        if choice != "delegate":
            return out
        return {**out, "sent": notify_delegated(core, conn, actor, facts, now_ts=at)}
    if not isinstance(deadline, (int, float)) or float(deadline) <= at:
        return {"refused": "deadline_past"}
    armed = due_mod.arm(conn, "wait_deadline", work_ref, float(deadline),
                        payload={"fact": fact, "letter": letter_id, "manager": actor},
                        now_ts=at)
    return {"decision": "wait", "work_ref": work_ref, "fact_key": fact,
            "due": armed}
