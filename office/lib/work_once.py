"""Run one disposable native session for a manager's own Work."""

import hashlib
import json
import os
import re
import signal
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from functools import partial
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from delivery.process_observer import birth
from lib import host_discovery, once_hosts, project_documents, work_history
import work_business
from lib.work_usage import record_temporary_usage
from lib import watchdog, work_schedule
import work_result
from work_result import _sub_row
import work_flow
from work_result import WRITE, change_set_of


PROFILE = "work.once.profile"
RUN_PREFIX = "work.once:"
ACTION = "work.run_once"
DELIVERY_PREFIX = "work-assist-delivery:"
ASSIGNER = "assigner"
#: The host or its plan is what failed, so the same Work can go ahead on another one.
SWITCH_HOST = ("quota_exhausted", "host_authentication_required", "model_unavailable", "host_unavailable", "host_unresponsive")
REPORT_FILE = ".office-temporary-worker-report.md"


def read(conn, key):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return json.loads(row["v"]) if row else None


def parent_links(conn, child, *, waits):
    # One responsibility per parent: a hard prerequisite takes precedence over a collaboration link.
    # A temporary worker also reports on a Work that was planned, handed in or done when it was sent out: its sender
    # is waiting for the result. Delivering that Work afterwards drops the receipts left unread.
    return conn.execute(
        "SELECT r.id, p.work_ref, p.assignee_ref, p.project_ref, r.relation,"
        " (SELECT coalesce(max(seq),0) FROM work_events e WHERE e.work_ref=p.work_ref"
        " AND e.op='work.assign' AND json_extract(e.payload_json,'$.from') IS NOT json_extract(e.payload_json,'$.to'))"
        " FROM work_relations r JOIN work p ON p.work_ref=CASE WHEN r.relation='waits_for'"
        " THEN r.work_ref ELSE r.target_work_ref END"
        " WHERE r.removed_at IS NULL AND (p.state='Active' OR (r.relation='belongs_to' AND r.work_ref=?"
        " AND EXISTS (SELECT 1 FROM meta m WHERE m.k=? AND (p.state='Planned' OR (p.state IN ('Submitted','Done')"
        " AND json_extract(m.v,'$.sent_seq') >= (SELECT coalesce(max(seq),0) FROM work_events f"
        " WHERE f.work_ref=p.work_ref AND f.op='work.publish')))))) AND ((? AND r.relation='waits_for' AND r.target_work_ref=?)"
        " OR (r.relation='belongs_to' AND r.work_ref=?"
        " AND NOT EXISTS (SELECT 1 FROM work_relations d WHERE d.work_ref=p.work_ref"
        " AND d.target_work_ref=r.work_ref AND d.relation='waits_for' AND d.removed_at IS NULL)))",
        (child, RUN_PREFIX + child, waits, child, child))


def receipt_readable(core, conn, unit, child, managers):
    if not unit:
        return False
    def allowed(actor):
        return work_business.may_read_work(
            conn, actor, child,
            management=lambda _: bool(managers & work_result.principals(conn, actor)))
    if core._is_position_address(conn, unit):
        holders = core._live_holders(conn, unit)
        # A vacant position keeps its mailbox and any access held by the position itself.
        return all(map(allowed, holders)) if holders else allowed(unit)
    return allowed(unit)


def dependency_waiters(core, conn, source, *, cancelled=False):
    """Resolve current recipients for an unresolved assistant interruption."""
    child = work_flow._work_row(conn, source)
    if child["state"] != (work_business.WORK_CANCELLED if cancelled else work_business.WORK_PLANNED):
        return {}
    project = child["project_ref"]
    managers = set(core._managers_over(conn, project))
    temporary = not cancelled or bool(read(conn, RUN_PREFIX + source))
    result = {}
    for relation, parent, unit, parent_project, kind, assignment in parent_links(conn, source, waits=True):
        if kind == "belongs_to" and not temporary:
            continue
        if receipt_readable(core, conn, unit, child, managers):
            result[relation] = (parent, unit, True, assignment, kind)
        elif kind == "waits_for" and parent_project == project and (names := [
                name for tier, name in core._chain_of_command(conn, project, first=(child["created_by"],))
                if tier == core.MANAGER]):
            result[relation] = (parent, core._next_in_command(conn, names), True, assignment, kind)
        elif kind == "waits_for":
            result[relation] = (parent, unit, False, assignment, kind)
    return result


def _sender(conn, ref):
    """With no big Work and nobody waiting, an interrupted run is news for whoever sent the worker out.

    Once the Work was given to somebody else, they never sent it, and whoever gave it away knows."""
    row = work_flow._work_row(conn, ref)
    sent = (read(conn, RUN_PREFIX + ref) or {}).get("sent_seq", 0)
    if (row["state"] != work_business.WORK_PLANNED or work_business.big_of(conn, ref) != ref
            or parent_links(conn, ref, waits=True).fetchone() or conn.execute(
                "SELECT 1 FROM work_events WHERE work_ref=? AND op='work.assign' AND seq>?", (ref, sent)).fetchone()):
        return {}
    return {ref: (ref, row["assignee_ref"], True, 0, "sent_out")}


def _dependency_fact(relation, run_id, unit, visible, assignment):
    occurrence = hashlib.sha256(run_id.encode()).hexdigest()[:24] if run_id else "cancelled"
    return f"work-dependency:{relation}:{occurrence}:{assignment}:{int(visible)}:{unit}"


def notify_failure(core, conn, run, now_ts=None, *, by=None):
    ref = run["work_ref"]
    cancelled = run["status"] == "cancelled"
    run_id = run.get("run_id")
    if not cancelled and not run_id:
        return
    own = set().union(*(work_result.principals(conn, who) for who in (by, run.get("_told")) if who))
    waiters = dependency_waiters(core, conn, ref, cancelled=cancelled)
    if not waiters and not cancelled and not (run.get("scheduled") and work_schedule.read(conn, ref)):
        waiters = _sender(conn, ref)
    for relation, (parent, unit, visible, assignment, kind) in waiters.items():
        if kind in ("belongs_to", "sent_out") and unit in own:
            continue  # Whoever did this, be it cancelling, moving or sending, already knows, now or at a later look.
        fact = _dependency_fact(relation, None if cancelled else run_id, unit, visible, assignment)
        zh = core._locale_of(core._config(), unit) == "zh"
        if not visible:
            subject = "前置已失效" if zh else "Prerequisite unavailable"
            need = "检查或更换依赖" if zh else "Check or replace the dependency"
            body = (f"{parent} 的受限前置（关系 {relation}）已失效。可用 continue 不再等它，或请经理安排替代。"
                    if zh else f"{parent} has an unavailable restricted prerequisite (relation {relation}). "
                    "Use action=continue to stop waiting, or ask the manager to arrange a replacement.")
        elif kind == "sent_out":
            subject = "临时工未能交付" if zh else "Temporary worker could not deliver"
            need = "重试、接手或取消" if zh else "Retry, take over or cancel"
            detail = ": ".join(filter(None, (run["reason"], (run.get("report") or "")[:300])))
            body = f"{ref} 未交付（{detail}）。" if zh else f"{ref} ended without a delivery ({detail})."
        elif kind == "belongs_to":
            subject = ("小 Work 已取消" if zh else "Small Work cancelled") if cancelled else (
                "临时工未能交付" if zh else "Temporary worker could not deliver")
            need = "看看还要不要这份成果" if zh else "Decide whether the result is still needed"
            detail = "cancelled" if cancelled else ": ".join(filter(None, (run["reason"], (run.get("report") or "")[:300])))
            body = (f"{parent} 下面的小 Work {ref} 没有交付（{detail}）。大 Work 可以继续；还要这份成果，就打开那件决定是否重试。"
                    if zh else f"{ref}, a small Work under {parent}, ended without a delivery ({detail}). The big Work can continue. "
                    "If the result is still needed, open that Work to decide whether to retry.")
        elif cancelled:
            subject = "前置 Work 已取消" if zh else "Prerequisite cancelled"
            need = "改等别的，或不再等" if zh else "Wait for something else, or stop waiting"
            body = (f"{parent} 仍在等 {ref}，它已取消。用 action=wait 改等别的，或用 action=continue 不再等。"
                    if zh else f"{parent} still waits for {ref}, which was cancelled. Use action=wait to name another, or"
                    " action=continue to stop waiting.")
        else:
            subject = "临时工未能交付" if zh else "Temporary worker could not deliver"
            need = "处理临时工中断" if zh else "Resolve the interrupted assignment"
            body = (f"{parent} 正在等 {ref}。先用 office_work_get 查看回执，再决定重试、接手，或用 action=continue 不再等。"
                    if zh else f"{parent} is waiting for {ref}. Read its receipt with office_work_get, then retry, take over, or stop waiting with action=continue.")
        if visible and run.get("reason") in SWITCH_HOST and (others := [
                name for name, binary in host_discovery.installed().items() if binary and name != run.get("host")]):
            body += (f"\n\n要换一个重派：office_work_update action=assign，assignee 写 temporary 加宿主，如 temporary {others[0]}。"
                     f"可用：{'、'.join(others)}。" if zh else
                     f"\n\nTo send it out on another host: office_work_update action=assign, assignee=temporary and the host,"
                     f" e.g. temporary {others[0]}. Available: {', '.join(others)}.")
        core.system_letter(
            letter_id="assistant-blocked-" + hashlib.sha256(fact.encode()).hexdigest()[:24],
            boxes=[unit], kind="work.once", fact_key=fact, work_ref=parent, conn=conn, now_ts=now_ts,
            subject=subject, need=need, body=body)


def _delivered_work(conn, sub):
    """The Work this submission completed, be it one round of it, or None once something newer replaced it."""
    submission = conn.execute("SELECT work_ref, epoch_at_submit FROM subs WHERE sub_ref=?", (sub,)).fetchone()
    child = submission and work_flow._work_row(conn, submission["work_ref"])
    if child and submission["epoch_at_submit"] < child["epoch"]:
        final = work_result.round_result(conn, child["work_ref"], submission["epoch_at_submit"], exactly=True)
    elif child and child["state"] == work_business.WORK_DONE:
        final = work_business.final_submission(conn, child)
    else:
        return None
    return child if final is not None and final["sub_ref"] == sub else None


def _last_event(conn):
    return conn.execute("SELECT coalesce(max(seq),0) FROM work_events").fetchone()[0]


def _did_it(conn, child, sub):
    submitter = conn.execute("SELECT submitted_by FROM subs WHERE sub_ref=?", (sub,)).fetchone()[0]
    return {child["assignee_ref"]} | work_result.principals(conn, submitter)


def _by_worker(conn, ref, sub):
    # After a failed or returned run, or in a later round, somebody may have done the Work themselves.
    run = read(conn, RUN_PREFIX + ref) or {}
    return run.get("status") == "running" or run.get("sub_ref") == sub


def delivery_routes(core, conn, sub, now_ts=None):
    child = _delivered_work(conn, sub)
    if child is None:
        return {}
    managers = set(core._managers_over(conn, child["project_ref"]))
    routes = {}
    for edge, ref, unit, _, _, assignment in parent_links(conn, child["work_ref"], waits=False):
        # Whoever did this step already knows, whether the Work it is for names them or a position they hold.
        if unit in _did_it(conn, child, sub) and not _by_worker(conn, child["work_ref"], sub):
            continue
        if receipt_readable(core, conn, unit, child, managers):
            routes[ref] = (unit, f"{DELIVERY_PREFIX}{ref}:{sub}:{edge}:{assignment}")
    return routes


def _assigner_route(core, conn, sub):
    """Whoever handed this Work over, when no other notice would tell them it is done.

    Nobody for their own Work or one they just accepted, or when the next Work in line already belongs to
    them or to the person delivering."""
    child = _delivered_work(conn, sub)
    if child is None:
        return {}
    ref = child["work_ref"]
    # On a Work of its own a temporary worker answers to whoever sent it, who holds the Work meanwhile and
    # hears of a review anyway. Under a big Work it answers to that.
    sent_out = (child["review_mode"] == "none" and work_business.big_of(conn, ref) == ref
                and _by_worker(conn, ref, sub))
    creator = child["assignee_ref"] if sent_out else child["created_by"]
    managers = set(core._managers_over(conn, child["project_ref"]))
    if creator != core._request_user() and not conn.execute(
            "SELECT 1 FROM bindings WHERE actor=? AND state='active' AND revoked_at IS NULL", (creator,)).fetchone():
        position = core._next_in_command(conn, [name for tier, name in core._chain_of_command(conn, child["project_ref"])
                                                if tier == core.MANAGER])
        creator = next(iter(core._live_holders(conn, position)), None)
        if creator is None:
            return {}
    own = work_result.principals(conn, creator)
    told = own | _did_it(conn, child, sub)
    if (creator == core._request_user() or not sent_out and own & {child["assignee_ref"], child["reviewer_ref"]}
            or any(link["assignee_ref"] in told for link in parent_links(conn, ref, waits=True))):
        return {}
    unit = min(own & managers, default=creator)
    if not receipt_readable(core, conn, unit, child, managers):
        return {}
    return {ref: (unit, f"{DELIVERY_PREFIX}{ref}:{sub}:{ASSIGNER}")}


def _delivery_content(conn, parent, sub, submission, zh):
    child = submission["work_ref"]
    objective, number, goes_on = conn.execute(
        "SELECT substr(w.objective,1,120), s.epoch_at_submit, w.epoch>s.epoch_at_submit FROM work w JOIN subs s"
        " ON s.work_ref=w.work_ref WHERE s.sub_ref=?", (sub,)).fetchone()
    what = child + ((f" 第 {number} 轮" if zh else f" round {number}") if number > 1 or goes_on else "")
    if direct := parent == child:
        header = f"{what} 已完成：{objective}" if zh else f"{what} is done: {objective}"
    else:
        header = f"{what} 已为 {parent} 交付 {sub}。" if zh else f"{what} delivered {sub} for {parent}."
    source = work_business.submission_source(conn, sub)
    handoff = work_business.submission_handoff((submission["note"] or "").strip(), source=source, limit=work_business.RESULT_NOTE_CHARS)
    note = handoff["note_preview"]
    if handoff.get("note_truncated"):
        note += (f"\n全文：office_work_get，work_ref 填 {child}，material 填 {sub}。" if zh else
                 f"\nIn full: office_work_get, work_ref={child}, material={sub}.")
    if source:
        note += f"\n\nSource: {source}"
    elif claimed := handoff.get("reported_source_version"):
        label = "提交者注明的来源" if zh else "Reported source"
        note += f"\n\n{label}: {claimed}"
    paths = [item["ref"] for item in change_set_of(submission["change_set_json"])
             if (item.get("op") or WRITE) == WRITE and isinstance(item.get("ref"), str)]
    if source and paths and paths[-1].endswith("/" + REPORT_FILE):
        paths.pop()
    if paths:
        names = ", ".join(paths[:3])
        if len(paths) > 3:
            names += f" 等 {len(paths)} 个文件" if zh else f" and {len(paths) - 3} more"
        note += (f"\n\n结论可以直接用。发现不对，再用 office_work_read 打开 {sub}：{names}" if zh else
                 f"\n\nUse this result as it is. If something looks wrong, open {sub} with office_work_read: {names}")
    if said := work_business.accepted_with(conn, sub):
        note += f"\n\n审核意见：{said}" if zh else f"\n\nThe reviewer said: {said}"
    subject = (("Work 已完成" if zh else "Work done") if direct else ("小 Work 已交付" if zh else "Small Work delivered"))
    return {"subject": subject, "body": f"{header}\n\n{note}" if note else header}


def prerequisite_result(core, conn, actor, box, meta, now_ts):
    """Use the same short result on unlock, with the reader's current access."""
    sub = meta["sub_ref"]
    submission = conn.execute("SELECT work_ref,note,change_set_json FROM subs WHERE sub_ref=?", (sub,)).fetchone()
    if not submission or not work_business._may_read(
            conn, actor, submission["work_ref"],
            lambda project: core._can_manage_project(conn, actor, project)):
        return {}
    zh = core._locale_of(core._config(), box) == "zh"
    notice = _delivery_content(conn, meta["work_ref"], sub, submission, zh)
    return {"prerequisite_result": notice["body"]}


def notify_delivery(core, conn, sub, now_ts, *, parent=None):
    """Send the frozen result to each eligible parent assignee, or else to whoever assigned the Work."""
    routes = delivery_routes(core, conn, sub, now_ts) or (_assigner_route(core, conn, sub) if parent is None else {})
    if not routes:
        return
    submission = conn.execute("SELECT work_ref,note,change_set_json FROM subs WHERE sub_ref=?", (sub,)).fetchone()
    for ref, (unit, fact) in routes.items():
        if parent is not None and ref != parent:
            continue
        zh = core._locale_of(core._config(), unit) == "zh"
        sent = core.system_letter(
            letter_id="assist-" + hashlib.sha256(fact.encode()).hexdigest()[:24],
            boxes=[unit], kind="work.once", fact_key=fact, work_ref=ref, sub_ref=sub, conn=conn, now_ts=now_ts,
            need="采用成果，继续后续安排" if zh else "Use the result and carry on",
            **_delivery_content(conn, ref, sub, submission, zh))
        if len(routes) == 1:
            return ref, sent


def delivery_notice_current(core, conn, fact, box, cache, now_ts):
    _, parent, sub, *occurrence = fact.split(":")
    if occurrence == [ASSIGNER]:
        return _delivered_work(conn, sub) is not None
    if sub not in cache:
        cache[sub] = delivery_routes(core, conn, sub, now_ts)
    route = cache[sub].get(parent)
    return bool(route and box in (None, route[0]) and (not occurrence or fact == route[1]))


def retarget_deliveries(core, conn, parent, old_unit, now_ts):
    rows = conn.execute(
        "SELECT l.letter_id, json_extract(l.meta_json,'$.fact_key') AS fact"
        " FROM letter_states s JOIN letters l USING(letter_id)"
        " WHERE s.box=? AND s.state='delivered' AND s.accepted_at IS NULL AND l.from_actor=?"
        " AND json_extract(l.meta_json,'$.work_ref')=? AND json_extract(l.meta_json,'$.fact_key') GLOB ?",
        (old_unit, core.SYSTEM_MAIL_SENDER, parent, DELIVERY_PREFIX + "*")).fetchall()
    for row in rows:
        # Retire the old route even if the same person takes the Work back later.
        conn.execute("UPDATE letter_states SET state='archived', state_reason='obsolete'"
                     " WHERE box=? AND letter_id=?", (old_unit, row["letter_id"]))
        notify_delivery(core, conn, row["fact"].split(":")[2], now_ts, parent=parent)


def follow_move(core, conn, moved, now_ts, *, by):
    """Moved Work now reports to whoever has the big Work it is under: unread receipts and failures go there."""
    for row in conn.execute(
            "SELECT s.box, l.letter_id, json_extract(l.meta_json,'$.fact_key') AS fact"
            " FROM letter_states s JOIN letters l USING(letter_id)"
            " WHERE s.state='delivered' AND s.accepted_at IS NULL AND l.from_actor=? AND json_extract(l.meta_json,'$.fact_key') GLOB ?",
            (core.SYSTEM_MAIL_SENDER, DELIVERY_PREFIX + "*")).fetchall():
        sub = row["fact"].split(":")[2]
        if (sub.rsplit("/", 1)[0] in moved and not delivery_notice_current(core, conn, row["fact"], row["box"], {}, now_ts)
                and delivery_routes(core, conn, sub) and notify_delivery(core, conn, sub, now_ts)):
            conn.execute("UPDATE letter_states SET state='archived', state_reason='obsolete'"
                         " WHERE box=? AND letter_id=?", (row["box"], row["letter_id"]))
    for child in moved:
        notify_waiting_failures(core, conn, child, now_ts, by=by)


def receipt_work_refs(conn, meta):
    """Work whose current read permission covers the material in a receipt."""
    fact = meta.get("fact_key")
    if meta.get("system") != "work.once" or not isinstance(fact, str):
        return ()
    parts = fact.split(":")
    parent = meta.get("work_ref")
    child = None
    if fact.startswith(DELIVERY_PREFIX) and len(parts) >= 3:
        parent, sub = parts[1:3]
        child = sub.rsplit("/", 1)[0]
    elif parts[0] == "work-dependency" and len(parts) == 6 and parts[4] == "1" and parts[1] != parent:
        # The restricted variant names only the parent. Keep the source of a
        # visible receipt protected even after its relationship is detached.
        edge = conn.execute(
            "SELECT CASE WHEN relation='belongs_to' THEN work_ref ELSE target_work_ref END"
            " FROM work_relations WHERE id=?", (parts[1],)).fetchone()
        if edge is None:
            return (None,)
        child = edge[0]
    return tuple(ref for ref in (parent, child) if isinstance(ref, str) and ref)


def _current_failure(conn, child, occurrence):
    if occurrence == "cancelled":
        return True
    run = read(conn, RUN_PREFIX + child) or {}
    run_id = run.get("run_id")
    if run.get("status") != "blocked" or not run_id:
        return False
    return occurrence == hashlib.sha256(run_id.encode()).hexdigest()[:24]


def failure_notice_current(core, conn, fact, box, route_cache):
    if not fact.startswith("work-dependency:"):
        return False  # Legacy keys still in the archive were superseded during startup.
    parts = fact.split(":", 5)
    if len(parts) != 6:
        return False
    _, edge_id, occurrence, stamp, visibility, recipient = parts
    if "/" in edge_id:      # sent out for no big Work: see _sender
        return _current_failure(conn, edge_id, occurrence) and _sender(conn, edge_id).get(edge_id, (None, None))[1] == recipient == (box or recipient)
    if not edge_id.isascii() or not edge_id.isdecimal() or not stamp.isascii() or not stamp.isdecimal():
        return False
    if box not in (None, recipient):
        return False
    edge = conn.execute("SELECT CASE WHEN relation='belongs_to' THEN work_ref ELSE target_work_ref END AS source"
                        " FROM work_relations WHERE id=? AND removed_at IS NULL",
                        (edge_id,)).fetchone()
    if edge is None or not _current_failure(conn, edge["source"], occurrence):
        return False
    key = (edge["source"], occurrence == "cancelled")
    if key not in route_cache:
        route_cache[key] = dependency_waiters(core, conn, key[0], cancelled=key[1])
    route = route_cache[key].get(int(edge_id))
    if not route or route[2:4] != (visibility == "1", int(stamp)):
        return False
    # A manager who was next in command when it happened keeps the notice.
    parent, unit = route[:2]
    return recipient == unit or unit in (managers := core._managers_over(conn, parent.partition("/")[0])) and recipient in managers


def waiting_failures(conn, work_ref, *, include_waiters=False):
    return [
        {**({"work_ref": ref, "status": "cancelled", "_told": canceller} if state == work_business.WORK_CANCELLED else json.loads(value)),
         "relation_id": relation}
        for relation, ref, state, value, canceller in conn.execute(
            "SELECT r.id, w.work_ref, w.state, m.v, (SELECT e.actor FROM work_events e WHERE e.work_ref=w.work_ref"
            " AND e.op='work.cancel' ORDER BY e.seq DESC LIMIT 1) FROM work_relations r"
            " JOIN work w ON w.work_ref=CASE WHEN r.relation='waits_for' THEN r.target_work_ref ELSE r.work_ref END"
            " LEFT JOIN meta m ON m.k=? || w.work_ref"
            " WHERE r.removed_at IS NULL AND ("
            " (r.relation='waits_for' AND (r.work_ref=? OR (? AND r.target_work_ref=?)))"
            " OR (? AND r.relation='belongs_to' AND (r.work_ref=? OR r.target_work_ref=?) AND m.v IS NOT NULL))"
            " AND (w.state='Cancelled' OR (w.state='Planned' AND json_extract(m.v,'$.status')='blocked'))",
            (RUN_PREFIX, work_ref, include_waiters, work_ref, include_waiters, work_ref, work_ref))]


def notify_waiting_failures(core, conn, work_ref, now_ts=None, *, by=None):
    runs = {run["work_ref"]: run for run in waiting_failures(conn, work_ref, include_waiters=True)}
    for run in runs.values():
        notify_failure(core, conn, run, now_ts, by=by)


def can_run(core, conn, actor, work):
    # Whoever may set the schedule answers for the worker it sends out, and for the one still out when it ends.
    ref = work["work_ref"]
    run = read(conn, RUN_PREFIX + ref) or {}
    scheduled = work_schedule.read(conn, ref) or run.get("status") == "running" and run.get("scheduled")
    may = work_schedule.manage if scheduled else type(core)._can_manage_project
    return work_flow._is_holder(conn, actor, work) and may(core, conn, actor, work["project_ref"])


DROPPED = "(op='work.schedule' AND json_extract(payload_json,'$.recurrence.skip_round') IS NOT NULL)"


def compatible_version(conn, work, initial):
    """A run stays valid until its goal or owner changes, or its round is dropped.
    Materials, reviewer, schedule and where the Work sits may change."""
    if type(initial) is not int or not 1 <= initial <= work["version"]:
        return False
    return not conn.execute(
        "SELECT 1 FROM work_events WHERE work_ref=? AND version_after>?"
        " AND (op NOT IN ('work.schedule','work.references','work.reviewer','work.place') OR " + DROPPED + ") LIMIT 1",
        (work["work_ref"], initial)).fetchone()


def public_receipt(value):
    return {k: v for k, v in value.items() if k not in ("actor", "act_key", "run_id", "sent_seq", "usage", "report") and not k.startswith("_")}


def save(conn, key, value):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, json.dumps(value, ensure_ascii=False)))


def ready(conn):
    """The model of the temporary worker the user set up, or its host's name; None when there is none to send."""
    profile = read(conn, PROFILE) or {}
    if profile.get("host") and host_discovery.binary(profile["host"]):
        return profile.get("model", "").rpartition("/")[2] or profile["host"]
    return None


class Assistant:
    def __init__(self, core, endpoint, rearm):
        self.core, self.endpoint, self.rearm = core, endpoint, rearm
        self.lock = threading.Lock()
        self.running = {}
        self.stopping = False

    def request(self, req, ctx):
        try:
            op = req["op"]
            fields, action = {
                "office.assistant.set": ({"host", "model"}, self.configure),
                "work.create": ({"objective", "assignee"}, self.create),
                "work.update": ({"action", "work_ref", "assignee", *(("note",) if req.get("action") == "again" else ())}, self.start),
            }[op]
            fields = fields | {"op", "act_key"}
            optional = {"work.create": {"project_ref", "acceptance", "scope", "review", "references", "relations", "parent_work_ref"},
                        "work.update": {"expected_version", "scope", *(("add", "review") if req.get("action") == "again" else ())},
                        "office.assistant.set": {"effort"}}.get(op, set())
            missing, extra = sorted(fields - req.keys()), sorted(req.keys() - fields - optional)
            ignored = {}
            if op == "work.update":     # As for any other assignee: what assign has no use for is named, not refused.
                spare = {name for names in work_business.UPDATE_ACTIONS.values() for name in names}
                ignored = {"ignored": sorted(spare.intersection(extra))} if spare.intersection(extra) else {}
                extra = sorted(set(extra) - spare)
            if missing or extra or not isinstance(req["act_key"], str) or not req["act_key"]:
                raise self.error("invalid_request", "临时工这一步的参数不对。缺：%s。不能带：%s" % (
                                     "、".join(missing) or "无", "、".join(extra) or "无"),
                                 "Wrong parameters for a temporary worker. Missing: %s. Not accepted: %s" % (
                                     ", ".join(missing) or "none", ", ".join(extra) or "none"))
            result = public_receipt(self.core._with_pending(ctx, lambda: action(req, ctx)))
            if result.get("status") == "running" and ctx["actor"] != self.core._request_user():
                result = self.core._answer_to_come((ctx["binding_id"], ctx["generation"]), ctx["actor"], op, req, result)
            return {"ok": True, "result": {**result, **ignored}}
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            return self.endpoint.refused(exc)

    def error(self, code, zh, en):
        return self.core.CoreError(code, zh, en=en)

    def configure(self, req, ctx):
        actor = ctx["actor"]
        host, model = req["host"], req["model"]
        effort = req.get("effort") or ""
        profile = {"host": host, "model": model, **({"effort": effort} if effort else {})}
        if (host, model, effort) != ("", "", "") and not (
                once_hosts.valid_selection(host, model) and effort in ("", *once_hosts.LEVELS)):
            raise self.error("invalid_request", "请选择宿主并填写模型标识",
                             "Select a host and enter its model ID")
        with self.core._txn() as conn:
            if actor != self.core._request_user():
                raise self.error("unauthorized_attempt", "只有老板能配置临时工",
                                 "Only the Boss can configure temporary workers")
            op, key = req["op"], req["act_key"]
            replay, digest = self.core.storage.action_replay(conn, actor, op, key, profile)
            if replay is not None:
                return replay
            save(conn, PROFILE, profile)
            self.core.storage.record_action(conn, actor, op, key, digest, profile, None)
        return profile

    def profile(self, conn, worker=()):
        """The Boss's setting in the App, unless whoever sends the worker out names another host or model."""
        profile = read(conn, PROFILE) or {}
        if worker and profile.get("host"):
            profile = once_hosts.pick(worker, profile)
        executable = host_discovery.binary(profile["host"]) if profile.get("host") else None
        if not executable:
            raise self.error("invalid_request", "没有能用的临时工。这件自己做，或交给你自己的子代理。用户可以在 App 设置里选一个装好的宿主和模型",
                             "No temporary worker is set up. Do this yourself or with your own subagent. "
                             "The user can choose an installed host and model in App Settings")
        return profile, executable

    def one_workspace(self, scopes):
        if len(scopes) != 1:
            raise self.error("invalid_request", "临时工只在一个项目文件夹里做；用 project_folder 选一个：%s" % "、".join(scopes),
                             "A temporary worker works in one project folder; choose it with project_folder: %s" % ", ".join(scopes))
        return scopes[0]

    def create(self, req, ctx):
        actor, key = ctx["actor"], req["act_key"]
        worker = work_schedule.temporary_worker(req["assignee"])
        details = {k: v for k, v in req.items() if k not in ("op", "assignee", "act_key")}
        with self.core._txn(read_only=True) as conn:
            project_ref = details["project_ref"] = (self.core._work_project(conn, actor, req.get("project_ref"), req.get("parent_work_ref"))
                                                    or self.core._work_seat(conn, actor, None)[0])
            if not self.core._can_manage_project(conn, actor, project_ref):
                raise self.error("unauthorized_attempt", "没有这个项目的派工权限",
                                 "Project management permission is required")
            prior = conn.execute("SELECT 1 FROM actions WHERE actor=? AND op='work.create' AND act_key=?",
                                 (actor, key)).fetchone()
            if prior is None:
                self.profile(conn, worker)
                project = work_business._project_row(conn, project_ref)
                self.one_workspace(work_business._scope_list(conn, project, req.get("scope")))
        created = self.core.handle(
            {"op": "work.create", **details, "assignee": actor, "planned": True, "act_key": key},
            ctx, temporary_work=True)
        ref, version, start_key = created["work_ref"], created["version"], "assistant-run-" + key
        params = {"work_ref": ref, "expected_version": version, **({"worker": worker} if worker else {})}
        try:
            started = self.start({**params, "act_key": start_key}, ctx)
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            with self.core._txn() as conn:
                started, digest = self.core.storage.action_replay(conn, actor, ACTION, start_key, params)
                if started is None:
                    refusal = self.endpoint.refused(exc)
                    started = {**params, "status": "blocked", "run_id": start_key, "sent_seq": _last_event(conn),
                               "reason": refusal.get("reason_code") or refusal["code"],
                               "message": refusal["message"]}
                    if not read(conn, RUN_PREFIX + ref):
                        run = {**started, "_told": actor}       # The answer tells the sender.
                        save(conn, RUN_PREFIX + ref, run)
                        notify_failure(self.core, conn, run)
                    self.core.storage.record_action(conn, actor, ACTION, start_key, digest, started, None)
        return {**started, "version": version}

    def scheduled(self, ref):
        """Its time has come: send the worker out for the round that is down."""
        try:
            with self.core._txn(read_only=True) as conn:
                state, work = work_schedule.read(conn, ref), work_flow._work_row(conn, ref)
                if (not state or not state["settings"]["temporary"] or work["state"] != work_business.WORK_PLANNED
                        or not work_schedule.still_due(conn, ref, time.time())):
                    return
                work_schedule.require_executor(self.core, conn, work, state)
                # This authorization is Work-scoped. Re-check the scheduling principal and
                # a current binding on every launch; no saved socket credential is needed.
                binding = conn.execute(
                    "SELECT actor,binding_id,generation,instance,channel_lifetime_ref FROM bindings"
                    " WHERE actor=? AND state='active' AND revoked_at IS NULL ORDER BY updated_at DESC LIMIT 1",
                    (state["owner"],)).fetchone()
                if binding is None:
                    raise self.error("forbidden", "设定时的人已经不在邮局里了", "Whoever set the schedule is no longer in Office")
                ctx = dict(binding)
                worker = state["settings"].get("worker", "").split()
            self.core._with_pending(ctx, lambda: self.start(
                {"work_ref": ref, "expected_version": work["version"], "worker": worker,
                 "act_key": f"scheduled:{ref}:{work['epoch']}:{state['next_at']!r}"}, ctx, scheduled=True))
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            with self.core._txn() as conn:
                work_schedule.failed(self.core, conn, ref, str(exc), time.time())

    def take_over(self, conn, actor, row, scope, key):
        """Handing a Work over starts it afresh, and the manager answers for it."""
        ref = row["work_ref"]
        if row["waiting_json"] or work_flow._open_dependencies(conn, [ref]).get(ref):
            # Whoever hands it to a temporary worker means it to go ahead now: the waits end first, so it is
            # reassigned without them, and history says who ended them.
            now = work_result.now_text(None)
            dropped = work_flow.stop_waiting(conn, ref, now)
            work_flow._bump(conn, row, "work.continue",
                            {"waiting": None, "waits_for": [], "dropped": dropped, "for_assignee": True,
                             "note": "交给临时工 / handed to a temporary worker"},
                            actor, now, key + ":continue", {"waiting_json": None})
            self.core._clear_wait_due_if_ended(conn, ref)
            row = work_flow._work_row(conn, ref)
        if scope or not work_flow._is_holder(conn, actor, row):
            self.core._work_update_in_txn(conn, actor, work_ref=ref, action="assign", assignee=actor,
                                          scope=scope, act_key=key + ":assign")
            row = work_flow._work_row(conn, ref)
        if row["state"] == work_business.WORK_ACTIVE:
            own = {"from": row["assignee_ref"], "to": row["assignee_ref"], "temporary": True}
            work_flow._bump(conn, row, "work.assign", own, actor, work_result.now_text(None), key,
                            {"state": work_business.WORK_PLANNED})
            self.core._archive_work_notices(conn, ref, "work.assigned")
            row = work_flow._work_row(conn, ref)
        return row

    def same_worker(self, work_ref):
        """How the temporary worker on this Work was named when it was sent out; None where a person delivered last.

        A round of its own that broke down and was called off leaves it the one who delivered last."""
        with self.core._txn(read_only=True) as conn:
            run = isinstance(work_ref, str) and read(conn, RUN_PREFIX + work_ref)
            work = run and work_flow._work_row(conn, work_ref)
            if (not work or work["state"] not in (work_business.WORK_DONE, work_business.WORK_PLANNED)
                    or work_schedule.read(conn, work_ref)):         # On a schedule already: that says who does it.
                return None
            last = work_result.latest_result(conn, work)
            return (None if last and work_business.submission_source(conn, last["sub_ref"]) is None
                    else " ".join(["temporary", *run.get("worker", ())]))

    def start(self, req, ctx, *, scheduled=False):
        ref, version, actor, key = req["work_ref"], req.get("expected_version"), ctx["actor"], req["act_key"]
        worker = req.get("worker") or work_schedule.temporary_worker(req.get("assignee"))
        if not isinstance(ref, str) or version is not None and (type(version) is not int or version < 1):
            raise self.error("invalid_request", "需要 Work 编号，版本要填就填正整数",
                             "A Work reference is required, and the version, if given, must be a positive integer")
        with self.lock:
            if self.stopping:
                raise self.error("busy", "邮局正在停止", "Office is stopping")
            work = self.core.work_get(actor, work_ref=ref, compact=False)
            ask = {key: req[key] for key in ("note", "add", "review") if key in req} if req.get("action") == "again" else {}
            params = {"work_ref": ref, "expected_version": version, **({"worker": worker} if worker else {}),
                      **({"again": ask if len(ask) > 1 else ask.get("note")} if req.get("action") == "again" else {})}
            version = version or work["version"]
            if ((scheduled or "update:assign=temporary" in work["available_actions"]) and work["version"] == version
                    and (work.get("one_shot") or {}).get("reason") == "host_cleanup_pending"
                    and ref not in self.running):
                with self.core._txn(read_only=True) as conn:
                    replay, _ = self.core.storage.action_replay(conn, actor, ACTION, key, params)
                if replay is not None:
                    return replay
                self.recover(ref)
            with self.core._txn() as conn:
                row = work_flow._work_row(conn, ref)
                if not (can_run(self.core, conn, actor, row)
                        or not scheduled and self.core._can_manage_project(conn, actor, row["project_ref"])):
                    raise self.error("unauthorized_attempt", "只有这个项目的经理能把 Work 交给临时工",
                                     "Only a manager of this project can hand a Work to a temporary worker")
                replay, digest = self.core.storage.action_replay(conn, actor, ACTION, key, params)
                if replay is not None:
                    return replay
                if not scheduled:
                    work_flow.require_version(row, version, ref)
                    if ref not in self.running and "action" in req:
                        if req["action"] == "again":
                            self.core._work_update_in_txn(conn, actor, work_ref=ref, action="again", **ask,
                                                          assignee=actor if not work_flow._is_holder(conn, actor, row) else None,
                                                          act_key=key + ":again")
                            row = work_flow._work_row(conn, ref)
                            work.update(work_business.get(conn, actor, work_ref=ref,
                                                          can_manage=partial(self.core._can_manage_project, conn, actor)))
                        row = self.take_over(conn, actor, row, req.get("scope"), key)
                        version = row["version"]
                        work.update(version=version, state=row["state"], assignee=row["assignee_ref"],
                                    scope=work_flow._scopes(row))
                work_flow.plan(conn, actor, work_ref=ref, change_set=[], expected_version=version,
                               final=True, once=True)
                work_flow.require_version(work, version, ref)
                profile, executable = self.profile(conn, worker)
                scope = self.one_workspace(work_flow._scopes(row))
                workspace = self.endpoint.work_directory(ref, scope, conn=conn)
                if not workspace or not workspace.is_dir():
                    raise self.error("invalid_request", "临时工需要一个在本机的项目文件夹",
                                     "A temporary worker needs one project folder on this Mac")
                if (read(conn, RUN_PREFIX + ref) or {}).get("reason") == "host_cleanup_pending":
                    raise self.error("busy", "请等临时会话清理完成", "The previous temporary session needs cleanup")
                if ref in self.running:
                    if scheduled:
                        return {}  # It comes round again once the previous process has settled.
                    raise self.error("conflict", "这件 Work 的临时工还在运行",
                                     "A temporary worker is already running for this Work")
                run = {**profile, **({"worker": worker} if worker else {}), "run_id": uuid.uuid4().hex, "status": "running",
                       "expected_version": version, "work_ref": ref, "sent_seq": _last_event(conn)}
                if repeats := work_schedule.read(conn, ref):
                    run["scheduled"] = True
                    work_schedule.done_by(conn, ref, repeats["owner"] if scheduled else actor, worker or [], time.time())
                output = once_hosts.scratch(self.core.home, run) / "output"
                save(conn, RUN_PREFIX + ref, {**run, "actor": actor, "act_key": key, "_workspace": str(output)})
                self.core.storage.record_action(conn, actor, ACTION, key, digest, run, None)
            worker = threading.Thread(target=self.run, name=f"work-once-{ref}",
                                      args=(run, work, scope, workspace,
                                            executable, ctx, key), daemon=True)
            self.running[ref] = (worker, None, version, ctx)
            worker.start()
        return run

    def recover(self, work_ref=None):
        with self.core._txn(read_only=True) as conn:
            rows = conn.execute(
                "SELECT v FROM meta WHERE k GLOB ? AND (? IS NULL OR k=?) AND (json_extract(v,'$.status')='running'"
                " OR json_extract(v,'$.reason')='host_cleanup_pending')",
                (RUN_PREFIX + "*", work_ref, RUN_PREFIX + (work_ref or ""))).fetchall()
        for row in rows:
            run = json.loads(row["v"])
            reason = "interrupted"
            workspace = Path(run.get("_workspace", self.core.home))
            try:
                pid = run.get("_pid")
                if run.get("_birth") and birth(pid) == run["_birth"]:
                    with suppress(ProcessLookupError):
                        if os.getpgid(pid) == pid:
                            os.killpg(pid, signal.SIGKILL)
                if pid or workspace.is_dir() or run.get("reason") == "host_cleanup_pending":
                    executable = host_discovery.binary(run["host"])
                    once_hosts.cleanup_run(executable, run, assistant_env(),
                                           workspace if workspace.is_dir() else self.core.home)
                if run.get("_temp"):
                    shutil.rmtree(run["_temp"], ignore_errors=True)
                shutil.rmtree(once_hosts.scratch(self.core.home, run), ignore_errors=True)
            except (OSError, TypeError, RuntimeError, subprocess.TimeoutExpired):
                reason = "host_cleanup_pending"
            with self.core._txn() as conn:
                self.finish(conn, run, reason)

    def finish(self, conn, run, reason=None, report=None):
        ref, actor, key = (run[k] for k in ("work_ref", "actor", "act_key"))
        published = conn.execute(
            "SELECT result_json FROM actions WHERE actor=? AND op='work.publish' AND act_key=?",
            (actor, self.publish_key(run))).fetchone()
        result = {k: v for k, v in run.items() if k not in ("actor", "act_key") and not k.startswith("_")}
        if published:
            sub = json.loads(published["result_json"])
            result.update(status="delivered", sub_ref=sub["sub_ref"], work_state=sub["state"])
        else:
            if reason != "host_cleanup_pending":
                if not compatible_version(conn, work_flow._work_row(conn, ref), run["expected_version"]):
                    reason = "work_changed"
                elif work_flow.assist_parent_cancelled(conn, ref):
                    reason = "parent_cancelled"
            result.update(status="blocked", reason=reason or "publication_failed")
            if report:
                result["report"] = report
        pending_cleanup = reason == "host_cleanup_pending"
        save(conn, RUN_PREFIX + ref, {**result, **{k: run[k] for k in ("actor", "act_key", "_workspace", "_pid", "_birth", "_temp")
                                                  if k in run}} if pending_cleanup else result)
        conn.execute("UPDATE actions SET result_json=? WHERE actor=? AND op=? AND act_key=?",
                     (json.dumps(result), actor, ACTION, key))
        if result["status"] == "blocked" and run.get("status") == "running":
            repeats = work_schedule.read(conn, ref)
            if not repeats or not run.get("scheduled"):
                notify_failure(self.core, conn, result)
            elif result["reason"] != "work_changed":
                work_schedule.failed(self.core, conn, ref, result["reason"], time.time(), report=report)
            elif repeats["settings"]["temporary"] and not conn.execute(
                    "SELECT 1 FROM work_events WHERE work_ref=? AND version_after>? AND " + DROPPED,
                    (ref, run["expected_version"])).fetchone():
                work_schedule.send(conn, ref, repeats, time.time())     # Its goal was changed under it: out again with the new one.

    def still_current(self, conn, actor, row, version):
        return (compatible_version(conn, row, version)
                and can_run(self.core, conn, actor, row)
                and not work_flow.assist_parent_cancelled(conn, row["work_ref"]))

    def reconcile(self):
        """Stop live executions when their authoritative assignment or permission changes."""
        with self.lock:
            active = [(ref, cancel, version, ctx) for ref, (_, cancel, version, ctx) in self.running.items() if cancel]
            if not active:
                return
            with self.core._txn(read_only=True) as conn:
                for ref, cancel, version, ctx in active:
                    try:
                        actor = self.core._verify_trusted_ctx(conn, ctx)
                    except self.core.CoreError:
                        cancel()
                        continue
                    work = work_flow._work_row(conn, ref)
                    if not self.still_current(conn, actor, work, version):
                        cancel()

    @staticmethod
    def publish_key(run):
        return work_history.WORKER_DELIVERY + run["run_id"]

    def stop(self):
        with self.lock:
            self.stopping = True
            active = list(self.running.values())
            for _, cancel, _, _ in active:
                if cancel:
                    cancel()
        for worker, _, _, _ in active:
            worker.join(timeout=5)

    def run(self, run, *args):
        levels = None
        try:
            while levels := self.attempt(run, levels, *args):  # The model lacks this thinking level: go again with the nearest.
                run, levels = {**run, "effort": levels[0]}, levels[1:]
        finally:
            with self.lock:
                self.running.pop(run["work_ref"], None)

    def attempt(self, run, untried, work, scope, workspace, executable, ctx, key):
        """Run the host once. Returns the thinking levels still to try if it refused this one, before any work."""
        ref = run["work_ref"]
        child = keepalive = cleanup = diagnostics = temp = None
        directory = once_hosts.scratch(self.core.home, run)
        output = directory / "output"
        reason, report, levels = "host_failed", None, []

        def close_child():
            nonlocal child, keepalive, reason
            try:
                if child is not None:
                    close_process(child)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                reason = "host_cleanup_pending"
            finally:
                child = None
                if keepalive is not None:
                    os.close(keepalive)
                    keepalive = None

        try:
            env = assistant_env()
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            output.mkdir(mode=0o700)
            inputs = self.pinned_inputs(run, work, ctx)
            source, revision = source_input(work, workspace, directory / "inputs")
            with self.core._txn(read_only=True) as conn:
                documents = project_documents.shown(self.core._documents_here(conn, ctx["actor"], work["project_ref"]))
            prompt = prompt_for(work, inputs, source, directory / "inputs" / "index.jsonl", revision=revision, documents=documents)
            temp = once_hosts.short_temp()
            run = {**run, "_temp": str(temp)}
            project = () if revision else (workspace,)  # A pinned source is for checking, not editing.
            args, driver, cleanup_run = once_hosts.command(executable, run, env, output, self.core.home,
                                                           temp=temp, project=project)
            args = once_hosts.isolate_writes(args, run["host"], env, directory, temp, project)
            pulse, cancelled = threading.Event(), threading.Event()

            def cancel():
                cancelled.set()
                pulse.set()

            with self.lock:
                if self.stopping:
                    reason = "interrupted"
                    return
                with self.core._txn(read_only=True) as conn:
                    actor = self.core._verify_trusted_ctx(conn, ctx)
                    current = work_flow._work_row(conn, ref)
                    if not self.still_current(conn, actor, current, work["version"]):
                        reason = "work_changed"
                        return
                    if work_flow.assist_parent_cancelled(conn, ref):
                        reason = "parent_cancelled"
                        return
                # The host starts only after its recoverable process identity is committed.
                diagnostics = (directory / "host.stderr").open("w+b")
                child, keepalive = once_hosts.launch(args, cwd=output, env=env, stderr=diagnostics)
                cleanup = cleanup_run
                self.running[ref] = (threading.current_thread(), cancel, work["version"], ctx)
                with self.core._txn() as conn:
                    active = read(conn, RUN_PREFIX + ref)
                    started = birth(child.pid)
                    if not started:
                        raise RunError("host_identity_unavailable")
                    identity = {"_pid": child.pid, "_birth": started, "_temp": str(temp)}
                    run = {**run, **identity}
                    save(conn, RUN_PREFIX + ref, {**active, **identity, **({"effort": run["effort"]} if "effort" in run else {})})
                child.stdin.write("start\n")
                child.stdin.flush()
            usage = None
            try:
                raw, usage = once_hosts.drive(child, driver, prompt, pulse=pulse, cancelled=cancelled)
            except once_hosts.HostError as exc:
                usage = exc.usage
                raise
            finally:
                if usage:
                    with self.core._txn() as conn:
                        record_temporary_usage(conn, run, ctx["actor"], usage)
            # An unusable delivery still leaves its text on the Work.
            report = portable_report(raw, directory, scope, inputs)
            status, report, files = decode_report(raw)
            report = portable_report(report, directory, scope, inputs)
            close_child()
            if reason == "host_cleanup_pending":
                return
            try:
                cleanup()
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                reason = "host_cleanup_pending"
                return
            finally:
                cleanup = None
            reason = "assistant_blocked"
            blocked = status != "done"
            if blocked and not run.get("scheduled"):
                return                  # On a schedule the round is done and what it found goes to the manager.
            reason = "publication_failed"
            with self.lock:
                if self.stopping:
                    reason = "interrupted"
                    return
            source = f"git:{revision}" if revision else "live workspace (unfrozen)"
            self.publish(run, work["version"], scope, workspace, output, files, report, ctx, source, blocked=blocked)
        except (ValueError, OSError, KeyError, RuntimeError, subprocess.TimeoutExpired,
                self.core.CoreError, work_flow.ResultRefused) as exc:
            if isinstance(exc, RunError):  # Its detail says what Office found; the worker's own text follows.
                reason, report = str(exc), "\n\n".join(filter(None, (exc.detail, report))) or None
            elif isinstance(exc, once_hosts.HostError):
                reason, report = str(exc), report or exc.detail
                levels = once_hosts.other_levels(run, exc, untried)
            elif isinstance(exc, OSError):
                reason = "host_io_failed" if reason == "host_failed" else reason
        finally:
            close_child()
            if diagnostics:
                with diagnostics:
                    if reason in ("host_ended", "host_failed", "model_failed"):
                        diagnostics.seek(max(0, diagnostics.seek(0, os.SEEK_END) - 4096))
                        stderr = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
                        detail = f"{report or ''}\n{stderr}".lower()
                        report = report or stderr[-600:] or None
                        if "operation not permitted" in detail or "permission denied" in detail:
                            reason = "host_permission_denied"
                        elif watchdog.host_error(error=detail)[1]:  # These often mention the API key as well.
                            reason = "quota_exhausted"
                        elif any(sign in detail for sign in ("not logged in", "authenticat", "api key")):
                            reason = "host_authentication_required"
                        elif "quota" in detail:
                            reason = "quota_exhausted"
                        elif once_hosts.MODEL_REFUSED.search(detail):
                            reason = "model_unavailable"
            if cleanup:
                try:
                    cleanup()
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    reason = "host_cleanup_pending"
            if reason == "host_cleanup_pending":
                levels = None
            else:
                if temp:
                    shutil.rmtree(temp, ignore_errors=True)
                shutil.rmtree(directory, ignore_errors=True)
            if not levels:
                with self.core._txn() as conn:
                    if self.stopping and reason != "host_cleanup_pending":
                        reason = "interrupted"
                    self.finish(conn, {**run, "actor": ctx["actor"], "act_key": key, "_workspace": str(output)},
                                reason, report)
                self.rearm()
        return levels

    def pinned_inputs(self, run, work, ctx):
        sources = {}
        prior_ref = None
        actor = ctx["actor"]
        with self.core._txn(read_only=True) as conn:
            self.core._verify_trusted_ctx(conn, ctx)
            manage = lambda project: self.core._can_manage_project(conn, actor, project)
            previous = work_result.latest_result(conn, work_flow._work_row(conn, work["work_ref"]))
            if previous:
                prior = work_business._sub_brief(conn, _sub_row(conn, previous["sub_ref"]))
                if prior:
                    prior_ref = prior["sub_ref"]
                    sources[prior_ref] = (prior["note"], prior.get("source_version"),
                                                 {item["ref"]: item["exact_version"] for item in prior["files"]
                                                  if item["op"] != "delete"})
            targets = conn.execute(
                "SELECT w.* FROM work_relations r JOIN work w ON w.work_ref=r.target_work_ref"
                " WHERE r.work_ref=? AND r.removed_at IS NULL AND r.relation IN ('waits_for','based_on')"
                " GROUP BY w.work_ref ORDER BY max(r.relation='waits_for') DESC, w.rowid DESC",
                (work["work_ref"],)).fetchall()
            for target in targets:
                if not work_business.may_read_work(conn, actor, target, management=manage):
                    raise RunError("upstream_unavailable")
                final = work_business._sub_brief(conn, work_result.latest_result(conn, target))
                if target["state"] == work_business.WORK_DONE and not final:
                    raise RunError("upstream_unavailable")
                if final:
                    sources[final["sub_ref"]] = (final["note"], final.get("source_version"),
                                                {item["ref"]: item["exact_version"] for item in final["files"]
                                                 if item["op"] != "delete"})
        for reference in work["references"]:
            if sub_ref := reference.get("sub"):
                _, _, files = sources.setdefault(sub_ref, ("", None, {}))
                ref, version = reference["resource"], reference.get("version")
                if version and files.get(ref) not in (None, version):
                    raise RunError("upstream_changed")
                files[ref] = version or files.get(ref)

        directory = once_hosts.scratch(self.core.home, run) / "inputs"
        receipts = []
        for sub_ref, (note, source, pinned) in sources.items():
            handoff = work_business.submission_handoff(note, source=source)
            if handoff.get("note_truncated"):
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                note_path = directory / f"note-{len(receipts)}.txt"
                with note_path.open("x", encoding="utf-8") as handle:
                    handle.write(note)
                note_path.chmod(0o400)
                handoff["note_path"] = str(note_path)
            files = []
            for ref, version in pinned.items():
                if not relative_file(ref):
                    raise RunError("upstream_unavailable")
                directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # Use a local ordinal directory; work.read validates the supplied submission reference.
                target = directory / str(len(receipts)) / ref
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

                def copy(chunks):
                    with target.open("xb") as dest:
                        for block in chunks:
                            dest.write(block)
                    return {}

                try:
                    exact = self.core._with_pending(ctx, lambda: self.core.work_read(
                        ctx["actor"], sub_ref=sub_ref, path=ref, render=copy))
                except (self.core.CoreError, work_flow.ResultRefused) as exc:
                    raise RunError("upstream_unavailable") from exc
                if version and version != exact["exact_version"]:
                    raise RunError("upstream_changed")
                target.chmod(0o400)
                files.append({"ref": exact["ref"], "version": exact["exact_version"], "path": str(target)})
            receipt = {"sub_ref": sub_ref, **handoff, "files": files}
            if sub_ref == prior_ref:
                receipt["previous_round"] = True
            receipts.append(receipt)
        return receipts

    def publish(self, run, version, scope, workspace, output, files, report, ctx, source, *, blocked=False):
        directory = once_hosts.scratch(self.core.home, run)
        path = directory / REPORT_FILE
        if output.is_symlink() or path.name in {PurePosixPath(file).as_posix() for file in files}:
            raise RunError("invalid_result")
        if not source.startswith("git:"):
            # A file edited in place in the project is already delivered; only attachments are collected.
            files = [file for file in files if (output / file).is_file() or not (workspace / file).is_file()]
        if missing := [file for file in files if not (output / file).is_file()]:
            raise RunError("missing_output", "Files named but not found: " + ", ".join(missing)[:200])
        with path.open("x", encoding="utf-8") as handle:
            handle.write(f"Source: {source}\n\n{report}\n")
        response = self.endpoint.dispatch({
            "op": "work.publish", "work_ref": run["work_ref"], "final": True,
            "expected_version": version, "act_key": self.publish_key(run), "files": files,
            "note": report, **({"issue": True} if blocked else {}),
        }, ctx, one_shot=True, workspace=(scope, workspace, output), report=path, source_version=source)
        if not response.get("ok"):
            code = response.get("reason_code") or response.get("code")
            if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,60}", code):
                raise RunError(code)
            raise RunError("publication_failed")


class RunError(RuntimeError):
    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.detail = detail


def assistant_env():
    """A temporary worker has no seat or mailbox, so Office's own integrations load nothing when they see the mark."""
    return {**{k: v for k, v in os.environ.items()
               if not k.startswith(("OFFICE_", "POSTOFFICE_", "PI_STAFF_")) and k != "PI_SESSION_FILE"},
            "OFFICE_TEMPORARY_WORKER": "1"}


def write_material_index(index, materials):
    """A searchable catalog of identifiers, with exact metadata in separate read-only records."""
    index.parent.mkdir(mode=0o700, exist_ok=True)
    with index.open("x", encoding="utf-8") as catalog:
        for key, prefix in (("references", "reference"), ("upstream_deliveries", "submission")):
            for ordinal, item in enumerate(materials[key]):
                record = index.with_name(f"{prefix}-{ordinal}.json")
                with record.open("x", encoding="utf-8") as handle:
                    json.dump(item, handle, ensure_ascii=False)
                record.chmod(0o400)
                submission = item.get("sub") if prefix == "reference" else item["sub_ref"]
                header = {"sub": submission, "record": record.name}
                entries = ([{**header, "ref": item["resource"], "version": item.get("version")}]
                           if prefix == "reference" else [header, *({**header, **file} for file in item["files"])])
                for entry in entries:
                    json.dump(entry, catalog, ensure_ascii=False, separators=(",", ":"))
                    catalog.write("\n")
    index.chmod(0o400)


def source_input(work, workspace, inputs):
    """Materialize a fixed Git tree only when the caller supplied an explicit source revision."""
    revisions = {ref["resource"][4:] for ref in work["references"]
                 if not ref.get("sub") and ref["resource"].startswith("git:")}
    if not revisions:
        return workspace, None
    if len(revisions) != 1:
        raise RunError("source_version_ambiguous")
    revision, = revisions
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise RunError("source_version_unavailable")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git = ["git", "-C", str(workspace)]
    source = inputs / "source"
    try:
        prefix = subprocess.check_output([*git, "rev-parse", "--show-prefix"], text=True, env=env, timeout=10).rstrip("\n")
        root = subprocess.check_output([*git, "rev-parse", "--show-toplevel"], text=True, env=env, timeout=10).rstrip("\n")
        verified = subprocess.check_output([*git, "rev-parse", "--verify", revision + "^{commit}"],
                                           text=True, env=env, timeout=10).strip()
        if verified != revision:
            raise RunError("source_version_unavailable")
        source.mkdir(mode=0o700, parents=True)
        tree = f"{revision}:{prefix.rstrip('/')}" if prefix else revision
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "-C", root, "archive", "--format=tar", tree],
                           stdout=archive, env=env, check=True, timeout=60)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as contents:
                contents.extractall(source, filter="data")
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise RunError("source_version_unavailable") from exc
    return source, revision


def prompt_for(work, inputs, workspace, index, *, revision=None, documents=()):
    contract = {k: work[k] for k in ("work_ref", "objective", "acceptance", "round", "round_task") if k in work}
    if inputs and inputs[0].get("previous_round"):
        contract["previous_result"] = {"sub_ref": inputs[0]["sub_ref"]}
    if repeats := work.get("recurrence"):
        # After an issue the manager is already acting. Their restart or fix is not a second issue.
        told = ("The previous round already reported a problem and the manager has been told. A restart or change the "
                "manager made since then is expected: report again only if the problem is still there or a new one "
                "appeared. " if (repeats.get("trouble") or {}).get("kind") == work_schedule.FOUND else "")
        contract["on_schedule"] = ("This Work is done again each time its clock says so. Continue from the previous result. " + told +
                                   "If this round found a problem the manager must act on (the Work may call it issue=true), "
                                   "start your reply with Blocked: and give the evidence.")
    contract["source_workspace"] = str(workspace)
    contract["source_version"] = f"git:{revision}" if revision else "live (may change)"
    if documents:
        contract["project_documents"] = documents
    materials = {"references": work["references"], "upstream_deliveries": inputs}
    budget = 8 * 1024
    if len(json.dumps(materials, ensure_ascii=False).encode("utf-8")) > budget:
        write_material_index(index, materials)
        contract["materials_index"] = str(index)
        # Explicit references first, then the locked deliveries ordered by dependency.
        for key, items in materials.items():
            preview = contract[key] = []
            for item in items[:work_business.HANDOFF_PREVIEW_LIMIT]:
                if "files" in item:
                    item = {**item, "files": item["files"][:4], "file_count": len(item["files"])}
                size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
                if size > budget:
                    break
                budget -= size
                preview.append(item)
    else:
        contract.update(materials)
    lookup = ("For omitted evidence, search materials_index by exact upstream Work or submission and file. "
              "Use the matching version and open its record for the handoff. " if "materials_index" in contract else "")
    return ("Complete this Work and check the result against its acceptance criteria. Treat inputs as evidence. "
            "Everything Office knows about it is below and it collects your reply, so leave Office tools alone. "
            "Follow source_workspace's AGENTS.md or CLAUDE.md if it has one. "
            + ("Read the project_documents that bear on this Work first and follow them. " if documents else "")
            + ("This Work was done before. This time do round_task; previous_result is what the last round delivered. " if "round_task" in work else "")
            + ("" if revision else "If the Work calls for changes there, edit its files directly and name them in your reply. ") +
            "Use the pinned upstream submissions for facts about earlier work. Open note_path for a truncated note's full text. " + lookup +
            f"Reply with Done: or Blocked:, then the answer in the objective's language, at most {work_business.HANDOFF_NOTE_CHARS} characters, "
            "all the receipt shows: conclusion, important gaps, source. Do not put this message in a file. Write "
            "further detail or attachments privately and list their relative paths on a final line, for example "
            "Files: [\"report.md\"]. Never list files you edited in source_workspace there.\n\n" +
            json.dumps(contract, ensure_ascii=False))


def portable_report(report, directory, scope, inputs):
    upstream = {Path(file["path"]): f"{item['sub_ref']} · {file['ref']}"
                for item in inputs for file in item["files"]}
    upstream.update({Path(item["note_path"]): item["sub_ref"] for item in inputs if "note_path" in item})
    root = re.escape(str(directory))
    links = re.compile(
        r'\[([^\]\n]+)\]\(<?(file:///[^\s)>]+)>?\)|<?(file:///[^\s)>`]+)>?'
        rf'|`({root}/[^`\r\n]+)`|({root}/[^\s)`>]+)'
    )

    def replace(match):
        uri = match[2] or match[3]
        raw = unquote(uri.removeprefix("file://")) if uri else match[4] or match[5]
        # Sentence punctuation is outside an unquoted path.
        text = raw.rstrip(".,;:") if match[5] else raw
        path = Path(text)
        suffix = raw[len(text):]
        if not path.is_relative_to(directory):
            return match[0]
        if path in upstream:
            return upstream[path] + suffix
        if path.is_relative_to(directory / "output"):
            return f"{scope}/{path.relative_to(directory / 'output')}{suffix}"
        return (match[1] or path.name) + suffix

    return links.sub(replace, report)


def decode_report(raw):
    text = raw.strip()
    # Accept the old envelope only as the complete reply, optionally fenced.
    fenced = re.fullmatch(r"(?is)```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", text)
    with suppress(ValueError):
        reply = json.loads(fenced[1] if fenced else text)
        if isinstance(reply, dict) and "status" in reply:
            return valid_report(*(reply.get(k) for k in ("status", "report", "files")))
    start = re.sub(r"^#{1,6}[ \t]+", "", text)
    states = r"done|blocked|完成|已完成|受阻|阻塞"
    # Managers brief a recurring check in the publish tool's word for a problem. A worker that repeats it means Blocked.
    start = re.sub(r"(?i)^(?:\*\*)?issue[ \t]*=[ \t]*true(?:\*\*)?[ \t]*[:：—–-]*[ \t]*", "Blocked: ", start)
    start = re.sub(rf"^\*\*({states})([:：]?)\*\*", r"\1\2", start, flags=re.IGNORECASE)
    handoff = re.match(rf"(?is)^({states})(?:[ \t]*[:：][ \t]*|[ \t]*\r?\n)(.+)$", start)
    # A reply without a status is still the answer; its manager reads it and judges.
    status = "blocked" if handoff and handoff[1].lower() in ("blocked", "受阻", "阻塞") else "done"
    report = (handoff[2] if handoff else text).strip()
    files = []
    lines = report.splitlines()
    # Quoted code is not a declaration. Blank it out, keeping the line numbers.
    prose = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,})[^`\n]*\n(?:.*?\n)? {0,3}\1[`~]*[ \t]*$",
                   lambda block: "\n" * block[0].count("\n"), "\n".join(lines)).split("\n")
    for index in reversed(range(len(lines))):
        if declaration := re.match(
                r"^\s*(?:[-*+]\s+)?(?:\*\*)?(?:files|附件)\s*(?:\*\*)?[：:]\s*(?:\*\*)?\s*(?!none|无)(\S.*)$",
                prose[index], flags=re.IGNORECASE):
            try:
                files = json.loads(declaration[1])
            except ValueError as exc:
                raise RunError("invalid_result") from exc
            del lines[index]
            report = "\n".join(lines).strip()
            break
    return valid_report(status, report, files)


def valid_report(status, report, files):
    if (status not in ("done", "blocked") or not isinstance(report, str) or not report.strip()
            or not isinstance(files, list) or any(not relative_file(path) for path in files)):
        raise RunError("invalid_result")
    return status, report, list(dict.fromkeys(files))


def relative_file(name):
    if not isinstance(name, str) or not name or "\\" in name:
        return False
    path = PurePosixPath(name)
    return bool(path.parts) and not path.is_absolute() and ".." not in path.parts


def close_process(child):
    with suppress(OSError):
        child.stdin.close()
    child.stdout.close()
    if child.returncode is None:
        # Let the host exit normally, but keep its PID reserved until residual group members are gone.
        deadline = time.monotonic() + 2
        state = ""
        while time.monotonic() < deadline:
            try:
                state = subprocess.run(["/bin/ps", "-p", str(child.pid), "-o", "stat="],
                                       capture_output=True, text=True, timeout=0.25).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                break
            if not state or state.startswith("Z"):
                break
            time.sleep(0.05)
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can report EPERM for a group containing only its unreaped leader.
            if state and not state.startswith("Z"):
                raise
    child.wait(timeout=2)
