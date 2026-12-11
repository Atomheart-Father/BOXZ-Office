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
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from delivery.process_observer import birth
from lib import host_discovery, once_hosts
import work_business
from lib.work_usage import record_temporary_usage
from lib import work_periodic
from work_result import _sub_row
import work_flow
from work_result import WRITE, change_set_of


PROFILE = "work.once.profile"
RUN_PREFIX = "work.once:"
ACTION = "work.run_once"
DELIVERY_PREFIX = "work-assist-delivery:"
REPORT_FILE = ".office-temporary-worker-report.md"


def read(conn, key):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return json.loads(row["v"]) if row else None


def parent_links(conn, child, *, waits):
    # One responsibility per parent: a hard prerequisite takes precedence over a collaboration link.
    return conn.execute(
        "SELECT r.id, p.work_ref, p.assignee_ref, p.project_ref, r.relation,"
        " (SELECT coalesce(max(seq),0) FROM work_events e WHERE e.work_ref=p.work_ref"
        " AND e.op='work.assign' AND json_extract(e.payload_json,'$.from') IS NOT json_extract(e.payload_json,'$.to'))"
        " FROM work_relations r JOIN work p ON p.work_ref=CASE WHEN r.relation='waits_for'"
        " THEN r.work_ref ELSE r.target_work_ref END"
        " WHERE r.removed_at IS NULL AND p.state='Active' AND ((? AND r.relation='waits_for' AND r.target_work_ref=?)"
        " OR (r.relation='belongs_to' AND r.work_ref=?"
        " AND NOT EXISTS (SELECT 1 FROM work_relations d WHERE d.work_ref=p.work_ref"
        " AND d.target_work_ref=r.work_ref AND d.relation='waits_for' AND d.removed_at IS NULL)))",
        (waits, child, child))


def receipt_readable(core, conn, unit, child, project, managers):
    if not unit:
        return False
    def allowed(actor):
        return work_business.may_read_work(
            conn, actor, child, project,
            management=lambda _: bool(managers & (work_business._positions_held(conn, actor) | {actor})))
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
    managers = set(core._project_managers(conn, project))
    project_row = work_business._project_row(conn, project, or_none=True)
    temporary = not cancelled or bool(read(conn, RUN_PREFIX + source))
    result = {}
    for relation, parent, unit, parent_project, kind, assignment in parent_links(conn, source, waits=True):
        if kind == "belongs_to" and not temporary:
            continue
        if receipt_readable(core, conn, unit, child, project_row, managers):
            result[relation] = (parent, unit, True, assignment, kind)
        elif kind == "waits_for" and parent_project == project and managers:
            manager = min(managers, key=lambda position: (not core._live_holders(conn, position), position))
            result[relation] = (parent, manager, True, assignment, kind)
        elif kind == "waits_for":
            result[relation] = (parent, unit, False, assignment, kind)
    return result


def _dependency_fact(relation, run_id, unit, visible, assignment):
    occurrence = hashlib.sha256(run_id.encode()).hexdigest()[:24] if run_id else "cancelled"
    return f"work-dependency:{relation}:{occurrence}:{assignment}:{int(visible)}:{unit}"


def notify_failure(core, conn, run, now_ts=None, *, by=None):
    ref = run["work_ref"]
    cancelled = run["status"] == "cancelled"
    run_id = run.get("run_id")
    if not cancelled and not run_id:
        return
    own = core._principals(by, conn) if by else ()
    for relation, (parent, unit, visible, assignment, kind) in dependency_waiters(core, conn, ref, cancelled=cancelled).items():
        if cancelled and kind == "belongs_to" and unit in own:
            continue  # Whoever cancelled their own helper already knows.
        fact = _dependency_fact(relation, None if cancelled else run_id, unit, visible, assignment)
        zh = core._locale_of(core._config(), unit) == "zh"
        if not visible:
            subject = "前置已失效" if zh else "Prerequisite unavailable"
            need = "检查或更换依赖" if zh else "Check or replace the dependency"
            body = (f"{parent} 的受限前置（关系 {relation}）已失效。可按 relation_id 移除，或请经理安排替代。"
                    if zh else f"{parent} has an unavailable restricted prerequisite (relation {relation}). "
                    "Remove it by relation_id or ask the manager to arrange a replacement.")
        elif kind == "belongs_to":
            subject = ("协作已取消" if zh else "Helper cancelled") if cancelled else (
                "临时工未能交付" if zh else "Temporary worker could not deliver")
            need = "确认协作结果" if zh else "Handle the collaboration outcome"
            detail = "cancelled" if cancelled else ": ".join(filter(None, (run["reason"], (run.get("report") or "")[:300])))
            body = (f"{parent} 的协作 {ref} 未交付（{detail}）。主单可继续；如仍需要成果，可查看该 Work 并决定是否重试。"
                    if zh else f"{ref}, a helper for {parent}, ended without a delivery ({detail}). The main Work can continue. "
                    "If the result is still needed, open that Work to decide whether to retry.")
        elif cancelled:
            subject = "前置 Work 已取消" if zh else "Prerequisite cancelled"
            need = "更换或移除前置" if zh else "Replace or remove the prerequisite"
            body = (f"{parent} 仍在等 {ref}。该前置已取消，请更换或移除这条依赖。"
                    if zh else f"{parent} still depends on {ref}. It was cancelled. Replace or remove the dependency.")
        else:
            subject = "临时工未能交付" if zh else "Temporary worker could not deliver"
            need = "处理临时工中断" if zh else "Resolve the interrupted assignment"
            body = (f"{parent} 正在等 {ref}。先用 office_work_get 查看回执，再决定重试、接手或移除前置。"
                    if zh else f"{parent} is waiting for {ref}. Read its receipt with office_work_get, then retry, take over, or remove the prerequisite.")
        core.system_letter(
            letter_id="assistant-blocked-" + hashlib.sha256(fact.encode()).hexdigest()[:24],
            boxes=[unit], kind="work.once", fact_key=fact, work_ref=parent, conn=conn, now_ts=now_ts,
            subject=subject, need=need, body=body)


def delivery_routes(core, conn, sub, now_ts=None):
    submission = conn.execute("SELECT work_ref FROM subs WHERE sub_ref=?", (sub,)).fetchone()
    if submission is None:
        return {}
    child = work_flow._work_row(conn, submission["work_ref"])
    if child["state"] != work_business.WORK_DONE:
        return {}
    final = work_business.final_submission(conn, child)
    if final is None or final["sub_ref"] != sub:
        return {}

    project = child["project_ref"]
    managers = set(core._project_managers(conn, project))
    project_row = work_business._project_row(conn, project, or_none=True)
    routes = {}
    for edge, ref, unit, _, _, assignment in parent_links(conn, child["work_ref"], waits=False):
        if unit == child["assignee_ref"] and not read(conn, RUN_PREFIX + child["work_ref"]):
            continue
        if receipt_readable(core, conn, unit, child, project_row, managers):
            routes[ref] = (unit, f"{DELIVERY_PREFIX}{ref}:{sub}:{edge}:{assignment}")
    return routes


def _delivery_content(conn, parent, sub, submission, zh):
    child = submission["work_ref"]
    header = f"{child} 已为 {parent} 交付 {sub}。" if zh else f"{child} delivered {sub} for {parent}."
    source = work_business.submission_source(conn, sub)
    handoff = work_business.submission_handoff((submission["note"] or "").strip(), source=source)
    note = handoff["note_preview"]
    if handoff.get("note_truncated"):
        more = f"\n全文见 {sub}。" if zh else f"\nFull result: {sub}."
        note = work_business.preview_note(note, work_business.HANDOFF_NOTE_CHARS - len(more)) + more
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
        label = "按需查证，直接读取对应成果" if zh else "Read the relevant frozen evidence if needed"
        calls = [json.dumps({"sub_ref": sub, "path": path}, ensure_ascii=False, separators=(",", ":"))
                 for path in paths[:3]]
        note += f"\n\n{label}\n" + "\n".join(f"office_work_read({args})" for args in calls)
        if len(paths) > len(calls):
            note += "\n" + work_periodic._evidence(sub, (), len(paths) - len(calls), zh)[0]
    return {"subject": "协作已交付" if zh else "Helper delivered",
            "body": f"{header}\n\n{note}" if note else header}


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


def upgrade_delivery_receipts(conn, refs=None, *, accepted_unit=None):
    """Restore old projected receipts as stored revisions without touching frozen rounds."""
    if refs is not None and not refs:
        return []
    scope = "" if refs is None else " AND s.letter_id IN (SELECT value FROM json_each(?))"
    args = (DELIVERY_PREFIX + "*", "\n\nSource: ", work_business.ASSIST_SOURCE_PREFIX)
    if refs is not None:
        args += (json.dumps(list(refs)),)
    legacy = conn.execute(
        "SELECT l.letter_id,s.box,s.state,json_extract(l.meta_json,'$.fact_key') AS fact,"
        " COALESCE(CASE WHEN json_valid(s.content_override_json) THEN json_extract(s.content_override_json,'$.subject') END,"
        " l.subject) AS view_subject,"
        " COALESCE(CASE WHEN json_valid(s.content_override_json) THEN json_extract(s.content_override_json,'$.body') END,"
        " l.body) AS view_body"
        " FROM letters l JOIN letter_states s USING(letter_id)"
        " WHERE l.from_actor='postoffice' AND json_valid(l.meta_json)"
        " AND json_extract(l.meta_json,'$.system')='work.once'"
        " AND json_extract(l.meta_json,'$.fact_key') GLOB ?"
        " AND ((s.content_override_json IS NULL AND (l.subject GLOB 'Assist delivered: *' OR l.subject GLOB '助理已交付：*'))"
        " OR (s.state IN ('delivered','archived') AND view_subject IN ('Assist delivered','助理已交付')"
        " AND instr(view_body,?)>0 AND NOT EXISTS (SELECT 1 FROM meta WHERE k=?||json_extract(l.meta_json,'$.sub_ref'))))"
        + scope +
        " AND NOT EXISTS (SELECT 1 FROM round_ref rr JOIN round r USING(token)"
        " WHERE rr.ref=s.letter_id AND rr.box=s.box AND rr.ref_state='active'"
        " AND r.state IN ('begun','unknown'))", args).fetchall()
    reopened = []
    for row in legacy:
        parts = row["fact"].split(":", 3)
        if len(parts) < 3:
            continue
        parent, sub = parts[1:3]
        submission = conn.execute("SELECT work_ref,note,change_set_json FROM subs WHERE sub_ref=?", (sub,)).fetchone()
        if submission is None:
            continue
        content = _delivery_content(conn, parent, sub, submission, row["view_subject"].startswith("助理已交付"))
        if content["body"] == row["view_body"] and content["subject"] == row["view_subject"]:
            continue
        reopen = row["box"] == accepted_unit and row["state"] == "delivered"
        conn.execute(
            "UPDATE letter_states SET content_override_json=?, content_version=content_version+1,"
            " accepted_at=CASE WHEN ? THEN NULL ELSE accepted_at END,"
            " accepted_channel=CASE WHEN ? THEN NULL ELSE accepted_channel END"
            " WHERE letter_id=? AND box=?",
            (json.dumps(content, ensure_ascii=False), reopen, reopen, row["letter_id"], row["box"]))
        if reopen:
            reopened.append(row["letter_id"])
    return reopened


def notify_delivery(core, conn, sub, now_ts, *, parent=None):
    """Send the frozen result to each currently eligible parent assignee."""
    routes = delivery_routes(core, conn, sub, now_ts)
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
            need="采用协作成果" if zh else "Use the collaboration result",
            **_delivery_content(conn, ref, sub, submission, zh))
        if len(routes) == 1:
            return ref, sent


def delivery_notice_current(core, conn, fact, box, cache, now_ts):
    _, parent, sub, *occurrence = fact.split(":")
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
    elif parts[0] == "work-once-blocked" and len(parts) == 5:
        child, _, parent, _ = parts[1:]
    elif parts[0] == "work-dependency" and len(parts) == 6 and parts[4] == "1":
        # The restricted variant names only the parent. Keep the source of a
        # visible receipt protected even after its relationship is detached.
        edge = conn.execute(
            "SELECT CASE WHEN relation='belongs_to' THEN work_ref ELSE target_work_ref END"
            " FROM work_relations WHERE id=?", (parts[1],)).fetchone()
        if edge is None:
            return (None,)
        child = edge[0]
    return tuple(ref for ref in (parent, child) if isinstance(ref, str) and ref)


def _current_failure(conn, child, occurrence, *, legacy=False):
    if occurrence == "cancelled":
        return True
    run = read(conn, RUN_PREFIX + child) or {}
    run_id = run.get("run_id")
    if run.get("status") != "blocked" or not run_id:
        return False
    return occurrence == (run_id if legacy else hashlib.sha256(run_id.encode()).hexdigest()[:24])


def failure_notice_current(core, conn, fact, box, route_cache):
    if not fact.startswith("work-dependency:"):
        return False  # Legacy keys still in the archive were superseded during startup.
    parts = fact.split(":", 5)
    if len(parts) != 6:
        return False
    _, edge_id, occurrence, stamp, visibility, recipient = parts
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
    return bool(route and route[1:4] == (recipient, visibility == "1", int(stamp)))


def upgrade_dependency_notices(core, conn):
    """Attach surviving legacy notices to their current dependency without reissuing delivery."""
    from delivery.selection import unresolved_refs

    legacy = conn.execute(
        "SELECT l.letter_id, l.created_at, json_extract(l.meta_json,'$.fact_key') AS fact,"
        " s.box, s.state, s.accepted_at FROM letters l JOIN letter_states s USING(letter_id)"
        " WHERE l.from_actor=? AND s.state_reason IS NOT 'obsolete' AND json_valid(l.meta_json)"
        " AND json_extract(l.meta_json,'$.system')='work.once'"
        " AND json_extract(l.meta_json,'$.fact_key') GLOB 'work-once-blocked:*'",
        (core.SYSTEM_MAIL_SENDER,)).fetchall()

    def retire(ref, box):
        conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                     " WHERE letter_id=? AND box=? AND state<>'archived'", (ref, box))

    for old in legacy:
        parts = old["fact"].split(":", 4)
        ref, box = old["letter_id"], old["box"]
        if len(parts) != 5:
            retire(ref, box)
            continue
        _, child, occurrence, parent, recipient = parts
        if (box != recipient or not _current_failure(conn, child, occurrence, legacy=True)
                or not conn.execute("SELECT 1 FROM work WHERE work_ref=?", (child,)).fetchone()):
            retire(ref, box)
            continue
        cancelled = occurrence == "cancelled"
        routes = dependency_waiters(core, conn, child, cancelled=cancelled)
        match = next(((relation, stamp) for relation, (down, unit, visible, stamp, kind) in routes.items()
                      if (down, unit, visible, kind) == (parent, recipient, True, "waits_for")), None)
        if match is None:
            retire(ref, box)
            continue
        relation, stamp = match
        since = conn.execute(
            "SELECT max(r.acted_at,coalesce((SELECT acted_at FROM work_events WHERE seq=?), ''))"
            " FROM work_relations r WHERE r.id=?", (stamp, relation)).fetchone()[0]
        if old["created_at"] < since:
            retire(ref, box)
            continue

        fact = _dependency_fact(relation, None if cancelled else occurrence, box, True, stamp)
        if other := core._system_letter_with_fact(conn, fact, [box]):
            state = conn.execute("SELECT state, accepted_at FROM letter_states WHERE letter_id=? AND box=?",
                                 (other, box)).fetchone()
            unresolved = unresolved_refs(conn, box, only=(ref, other))
            if old["state"] != "archived" and (
                    state["state"] == "archived" or state["accepted_at"]
                    or (other in unresolved and ref not in unresolved and not old["accepted_at"])):
                retire(ref, box)
                continue
            retire(other, box)
        conn.execute("UPDATE letters SET meta_json=json_set(meta_json,'$.fact_key',?) WHERE letter_id=?",
                     (fact, ref))


def waiting_failures(conn, work_ref, *, include_waiters=False):
    return [
        {**({"work_ref": ref, "status": "cancelled"} if state == work_business.WORK_CANCELLED else json.loads(value)),
         "relation_id": relation}
        for relation, ref, state, value in conn.execute(
            "SELECT r.id, w.work_ref, w.state, m.v FROM work_relations r"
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


def can_run(core, conn, actor, work, *, cycle=None):
    if cycle is not None:
        state = work_periodic.read(conn, work["work_ref"])
        active = (state or {}).get("active") or {}
        return (active.get("cycle") == cycle and active.get("temporary") is True
                and actor == state["owner"] and work_periodic.valid_executor(core, conn, work, actor))
    return (work_flow._is_holder(conn, actor, work)
            and core._can_manage_project(conn, actor, work["project_ref"]))


def public_receipt(value):
    return {k: v for k, v in value.items() if k not in ("actor", "act_key", "run_id", "usage", "report") and not k.startswith("_")}


def save(conn, key, value):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, json.dumps(value, ensure_ascii=False)))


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
                "work.create": ({"project_ref", "objective", "relations", "temporary"}, self.create),
                "work.update": ({"action", "work_ref", "expected_version"}, self.start),
            }[op]
            fields = fields | {"op", "act_key"}
            optional = {"acceptance", "scope", "review", "references"} if op == "work.create" else set()
            if not fields <= req.keys() <= fields | optional or not isinstance(req["act_key"], str) or not req["act_key"]:
                raise self.error("invalid_request", "请提供此操作所需的参数",
                                 "Provide the parameters required by this action")
            result = self.core._with_pending(ctx, lambda: action(req, ctx))
            return {"ok": True, "result": public_receipt(result)}
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            return self.endpoint.refused(exc)

    def error(self, code, zh, en):
        return self.core.CoreError(code, zh, en=en)

    def configure(self, req, ctx):
        actor = ctx["actor"]
        host, model = req["host"], req["model"]
        profile = {"host": host, "model": model}
        if (host, model) != ("", "") and not once_hosts.valid_selection(host, model):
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

    def profile(self, conn):
        profile = read(conn, PROFILE) or {}
        executable = host_discovery.binary(profile["host"]) if profile.get("host") else None
        if not executable:
            raise self.error("invalid_request", "请在 App 设置中选择已安装的宿主和模型",
                             "Choose an installed host and model in App Settings")
        return profile, executable

    def create(self, req, ctx):
        actor, key = ctx["actor"], req["act_key"]
        details = {k: v for k, v in req.items() if k not in ("op", "temporary", "act_key")}
        with self.core._txn(read_only=True) as conn:
            if not self.core._can_manage_project(conn, actor, req["project_ref"]):
                raise self.error("unauthorized_attempt", "没有这个项目的派工权限",
                                 "Project management permission is required")
            prior = conn.execute("SELECT 1 FROM actions WHERE actor=? AND op='work.create' AND act_key=?",
                                 (actor, key)).fetchone()
            if prior is None:
                self.profile(conn)
                project = work_business._project_row(conn, req["project_ref"])
                if len(work_business._scope_list(conn, project, req.get("scope"))) != 1:
                    raise self.error("invalid_request", "请选择一个工作区", "Choose one workspace")
        created = self.core.handle(
            {"op": "work.create", **details, "assignee": actor, "planned": True, "act_key": key},
            ctx, temporary_work=True)
        ref, version, start_key = created["work_ref"], created["version"], "assistant-run-" + key
        params = {"work_ref": ref, "expected_version": version}
        try:
            started = self.start({**params, "act_key": start_key}, ctx)
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            with self.core._txn() as conn:
                started, digest = self.core.storage.action_replay(conn, actor, ACTION, start_key, params)
                if started is None:
                    refusal = self.endpoint.refused(exc)
                    started = {**params, "status": "blocked", "run_id": start_key,
                               "reason": refusal.get("reason_code") or refusal["code"],
                               "message": refusal["message"]}
                    if not read(conn, RUN_PREFIX + ref):
                        save(conn, RUN_PREFIX + ref, started)
                        notify_failure(self.core, conn, started)
                    self.core.storage.record_action(conn, actor, ACTION, start_key, digest, started, None)
        return {**started, "version": version}

    def scheduled(self, ref, cycle):
        try:
            with self.core._txn(read_only=True) as conn:
                state = work_periodic.read(conn, ref)
                active = (state or {}).get("active") or {}
                if active.get("cycle") != cycle or not active.get("launch") or state["paused"]:
                    return
                # This authorization is Work-scoped. Re-check the scheduling principal and
                # a current binding on every launch; no saved socket credential is needed.
                binding = conn.execute(
                    "SELECT actor,binding_id,generation,instance,channel_lifetime_ref FROM bindings"
                    " WHERE actor=? AND state='active' AND revoked_at IS NULL ORDER BY updated_at DESC LIMIT 1",
                    (state["owner"],)).fetchone()
                if binding is None:
                    raise self.error("forbidden", "周期 Work 设置人已离线或撤权", "The scheduler has no active binding")
                ctx = dict(binding)
                version = work_flow._work_row(conn, ref)["version"]
            self.core._with_pending(ctx, lambda: self.start(
                {"work_ref": ref, "expected_version": version, "act_key": f"periodic:{ref}:{cycle}"},
                ctx, cycle=cycle))
        except (self.core.CoreError, work_flow.ResultRefused) as exc:
            with self.core._txn() as conn:
                work_periodic.failed(self.core, conn, ref, cycle, str(exc), time.time())

    def start(self, req, ctx, *, cycle=None):
        ref, version, actor, key = req["work_ref"], req["expected_version"], ctx["actor"], req["act_key"]
        if not isinstance(ref, str) or type(version) is not int or version < 1:
            raise self.error("invalid_request", "需要 Work 编号和正整数版本",
                             "A Work reference and positive version are required")
        with self.lock:
            if self.stopping:
                raise self.error("busy", "邮局正在停止", "Office is stopping")
            work = self.core.work_get(actor, work_ref=ref, compact=False)
            params = {"work_ref": ref, "expected_version": version}
            if ((cycle is not None or "update:run_once" in work["available_actions"]) and work["version"] == version
                    and (work.get("one_shot") or {}).get("reason") == "host_cleanup_pending"
                    and ref not in self.running):
                with self.core._txn(read_only=True) as conn:
                    replay, _ = self.core.storage.action_replay(conn, actor, ACTION, key, params)
                if replay is not None:
                    return replay
                self.recover(ref)
            with self.core._txn() as conn:
                row = work_flow._work_row(conn, ref)
                if not can_run(self.core, conn, actor, row, cycle=cycle):
                    raise self.error("unauthorized_attempt", "只能委托自己承办的项目 Work",
                                     "You can only delegate Work you manage and are assigned to")
                replay, digest = self.core.storage.action_replay(conn, actor, ACTION, key, params)
                if replay is not None:
                    return replay
                work_flow.plan(conn, actor, work_ref=ref, change_set=[], expected_version=version,
                               final=cycle is None, once=True)
                work_flow.require_version(work, version, ref)
                profile, executable = self.profile(conn)
                scopes = work_flow._scopes(row)
                workspace = self.endpoint.work_directory(ref, scopes[0], conn=conn) if len(scopes) == 1 else None
                if not workspace or not workspace.is_dir():
                    raise self.error("invalid_request", "临时工需要一个已登记的本地工作目录",
                                     "Temporary workers require one registered local workspace")
                if (read(conn, RUN_PREFIX + ref) or {}).get("reason") == "host_cleanup_pending":
                    raise self.error("busy", "请等临时会话清理完成", "The previous temporary session needs cleanup")
                if ref in self.running:
                    if cycle is not None:
                        return {}  # The reserved deadline will retry after the previous process settles.
                    raise self.error("conflict", "这件 Work 的临时工还在运行",
                                     "A temporary worker is already running for this Work")
                run = {**profile, "run_id": uuid.uuid4().hex, "status": "running", "expected_version": version,
                       "work_ref": ref}
                if cycle is not None:
                    periodic = work_periodic.read(conn, ref)
                    if (periodic["paused"] or not periodic["active"].get("launch") or row["waiting_json"]
                            or work_flow._open_dependencies(conn, [ref]).get(ref)):
                        raise self.error("conflict", "周期 Work 当前无法开始", "Recurring Work is unavailable to start")
                    run["cycle"] = cycle
                    work_periodic.started(conn, ref, periodic, time.time())
                output = once_hosts.scratch(self.core.home, run) / "output"
                save(conn, RUN_PREFIX + ref, {**run, "actor": actor, "act_key": key, "_workspace": str(output)})
                self.core.storage.record_action(conn, actor, ACTION, key, digest, run, None)
            worker = threading.Thread(target=self.run, name=f"work-once-{ref}",
                                      args=(run, work, scopes[0], workspace,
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
            result.update(status="blocked" if sub.get("cycle_blocked") else "delivered",
                          sub_ref=sub["sub_ref"], work_state=sub["state"])
            if sub.get("cycle_blocked"):
                result.update(reason="assistant_blocked", report=report)
        else:
            if reason != "host_cleanup_pending":
                if not work_periodic.compatible_version(conn, work_flow._work_row(conn, ref), run["expected_version"]):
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
            if run.get("cycle") is None:
                notify_failure(self.core, conn, result)
            else:
                work_periodic.failed(self.core, conn, ref, run["cycle"], result["reason"], time.time(), report=report)

    def still_current(self, conn, actor, row, version):
        cycle = (read(conn, RUN_PREFIX + row["work_ref"]) or {}).get("cycle")
        return (work_periodic.compatible_version(conn, row, version)
                and can_run(self.core, conn, actor, row, cycle=cycle)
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
        return "assistant-publish-" + run["run_id"]

    def stop(self):
        with self.lock:
            self.stopping = True
            active = list(self.running.values())
            for _, cancel, _, _ in active:
                if cancel:
                    cancel()
        for worker, _, _, _ in active:
            worker.join(timeout=5)

    def run(self, run, work, scope, workspace, executable, ctx, key):
        ref = run["work_ref"]
        child = keepalive = cleanup = diagnostics = temp = None
        directory = once_hosts.scratch(self.core.home, run)
        output = directory / "output"
        reason, report = "host_failed", None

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
            prompt = prompt_for(work, inputs, source, directory / "inputs" / "index.jsonl", revision=revision)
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
                    cycle = run.get("cycle")
                    if cycle is not None and not work_periodic.admit_host(conn, ref, cycle):
                        reason = "work_changed"
                        return
                    identity = {"_pid": child.pid, "_birth": started, "_temp": str(temp)}
                    run = {**run, **identity}
                    save(conn, RUN_PREFIX + ref, {**active, **identity})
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
            if blocked and (run.get("cycle") is None or not files):
                return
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
                        elif any(sign in detail for sign in ("not logged in", "authenticat", "api key")):
                            reason = "host_authentication_required"
                        elif re.search(r"quota|usage limit|insufficient[ _](\w+ )?(balance|credit|fund)", detail):
                            reason = "quota_exhausted"
            try:
                if cleanup:
                    try:
                        cleanup()
                    except (OSError, RuntimeError, subprocess.TimeoutExpired):
                        reason = "host_cleanup_pending"
                if reason != "host_cleanup_pending":
                    if temp:
                        shutil.rmtree(temp, ignore_errors=True)
                    shutil.rmtree(directory, ignore_errors=True)
                with self.core._txn() as conn:
                    if self.stopping and reason != "host_cleanup_pending":
                        reason = "interrupted"
                    self.finish(conn, {**run, "actor": ctx["actor"], "act_key": key, "_workspace": str(output)},
                                reason, report)
                self.rearm()
            finally:
                with self.lock:
                    self.running.pop(ref, None)

    def pinned_inputs(self, run, work, ctx):
        sources = {}
        prior_ref = None
        actor = ctx["actor"]
        with self.core._txn(read_only=True) as conn:
            self.core._verify_trusted_ctx(conn, ctx)
            manage = lambda project: self.core._can_manage_project(conn, actor, project)
            if run.get("cycle") and (previous := work_periodic.previous_success(conn, work["work_ref"])):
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
                (work["work_ref"],))
            for target in targets:
                project = work_business._project_row(conn, target["project_ref"], or_none=True)
                if not work_business.may_read_work(conn, actor, target, project, management=manage):
                    raise RunError("upstream_unavailable")
                if target["state"] == work_business.WORK_DONE:
                    final = work_business._sub_brief(conn, work_business.final_submission(conn, target))
                    if not final:
                        raise RunError("upstream_unavailable")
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
                receipt["periodic_previous"] = True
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
            "op": "work.publish", "work_ref": run["work_ref"], "final": run.get("cycle") is None,
            "expected_version": version, "act_key": self.publish_key(run), "files": files,
            "note": report, **({"cycle": run["cycle"], "issue": blocked} if "cycle" in run else {}),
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
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("OFFICE_", "POSTOFFICE_", "PI_STAFF_")) and k != "PI_SESSION_FILE"}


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


def prompt_for(work, inputs, workspace, index, *, revision=None):
    contract = {k: work[k] for k in ("work_ref", "objective", "acceptance") if k in work}
    if periodic := work.get("recurrence"):
        contract["cycle"] = periodic["active"]
        if inputs and inputs[0].get("periodic_previous"):
            contract["previous_result"] = {"sub_ref": inputs[0]["sub_ref"]}
        # After an issue the manager is already acting. Their restart or fix is not a second issue.
        told = ("Your previous run already reported a problem and the manager has been told. A restart or change the "
                "manager made since then is expected: report again only if the problem is still there or a new one "
                "appeared. " if periodic.get("last_issue") else "")
        contract["cycle_instruction"] = ("Continue from the previous result. " + told + "If this run found a problem the manager must "
                                         "act on (the Work may call it issue=true), start your reply with Blocked: and give the evidence.")
    contract["source_workspace"] = str(workspace)
    contract["source_version"] = f"git:{revision}" if revision else "live (may change)"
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
            + ("" if revision else "If the Work calls for changes there, edit its files directly and name them in your reply. ") +
            "Use the pinned upstream submissions for facts about earlier work. Open note_path for a truncated note's full text. " + lookup +
            f"Reply with Done: or Blocked:, then the answer in at most {work_business.HANDOFF_NOTE_CHARS} characters, "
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
    if not handoff and re.search(r"\b(?:quota reached|quota exhausted|quota exceeded)\b", text, re.IGNORECASE):
        raise RunError("quota_exhausted")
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
