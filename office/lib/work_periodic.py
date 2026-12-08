"""Scheduling and receipts for recurring Work, on the existing due and mail ledgers."""
import hashlib
import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from delivery import due
from delivery.worker import Handler
from work_result import ResultRefused, responsible_people
from storage import PROJECT_ARCHIVE_PREFIX

PREFIX = "work.periodic:"
RUN = "work_periodic"
DIGEST = "work_digest"
TICK = "work.cycle"
REPORT = "work.digest"
ISSUE = "work.cycle_issue"


def supervision_notice(fact):
    return isinstance(fact, str) and fact.startswith(f"{ISSUE}:") and ":supervision:" in fact


def read(conn, ref):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (PREFIX + ref,)).fetchone()
    return json.loads(row[0]) if row else None


def save(conn, ref, state):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (PREFIX + ref, json.dumps(state, ensure_ascii=False)))


def manage(core, conn, actor, project, now=None):
    if core._can_manage_project(conn, actor, project, now):
        return True
    if actor != core._request_user() and not core._is_governance(conn, actor):
        return False
    row = conn.execute("SELECT visibility FROM projects WHERE project_ref=?", (project,)).fetchone()
    return bool(row and row["visibility"] != "private")


def _invalid():
    return ResultRefused("invalid_request", "请检查周期、时区和汇报设置",
                         en="Check the recurrence, time zone and reporting settings", field="recurrence")


def _clock(value):
    if not isinstance(value, dict) or set(value) != {"time", "days"}:
        raise _invalid()
    try:
        hour, minute = (int(part) for part in value["time"].split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise _invalid() from None
    days = value["days"]
    if not isinstance(days, list) or not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
        raise _invalid()
    return {"time": f"{hour:02}:{minute:02}", "days": sorted(set(days))}


def settings(value):
    fields = {"interval", "at", "timezone", "report_every", "report_at", "temporary", "recipient"}
    if not isinstance(value, dict) or value.keys() - fields:
        raise _invalid()
    interval, at = value.get("interval"), value.get("at")
    if (interval is None) == (at is None):
        raise _invalid()
    if interval is not None and (type(interval) is not int or not 1 <= interval <= 365 * 86400):
        raise _invalid()
    zone = value.get("timezone", "UTC")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise _invalid() from None
    report_every, report_at = value.get("report_every"), value.get("report_at")
    if report_every is not None and (report_at is not None or type(report_every) is not int or report_every < 1):
        raise _invalid()
    temporary, recipient = value.get("temporary", False), value.get("recipient", "")
    if type(temporary) is not bool or not isinstance(recipient, str):
        raise _invalid()
    return {**({"at": _clock(at)} if at is not None else {"interval": interval}),
            "timezone": zone, "temporary": temporary, "recipient": recipient.strip().removeprefix("@"),
            **({"report_every": report_every} if report_every else {}),
            **({"report_at": _clock(report_at)} if report_at is not None else {})}


def _next(spec, at, key):
    clock = spec.get(key)
    if clock is None:
        return at + spec["interval"]
    now = datetime.fromtimestamp(at, ZoneInfo(spec["timezone"]))
    hour, minute = (int(part) for part in clock["time"].split(":"))
    for offset in range(8):
        day = now + timedelta(days=offset)
        candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0).timestamp()
        if day.weekday() in clock["days"] and candidate > at:
            return candidate


def _letter(core, conn, work, unit, kind, occurrence, title, body, need, at, sub_ref=None):
    fact = f"{kind}:{work}:{occurrence}"
    letter_id = "periodic-" + hashlib.sha256(fact.encode()).hexdigest()[:24]
    core.system_letter(letter_id=letter_id, boxes=[unit], kind=kind, fact_key=fact, work_ref=work,
                       sub_ref=sub_ref, subject=title, body=body, need=need, conn=conn, now_ts=at)
    return letter_id


def schedule(conn, ref, state, at, *, run=True, digest=True, previous_run=None, previous_digest=None):
    spec = state["settings"]
    queued = state.get("active")
    if run and not state["paused"]:
        when = previous_run if previous_run is not None else _next(spec, at, "at")
        if queued and queued.get("launch"):
            if previous_run is None or "next_at" not in queued:
                queued["next_at"] = when
            when = min(when, at + 1)
        due.arm(conn, RUN, ref, when, now_ts=at)
    elif run:
        due.clear(conn, RUN, ref, now_ts=at)
    if digest and not state["paused"] and spec.get("report_at"):
        when = previous_digest if previous_digest is not None else _next(spec, at, "report_at")
        due.arm(conn, DIGEST, ref, when, now_ts=at)
    elif digest:
        due.clear(conn, DIGEST, ref, now_ts=at)


def restore_schedule(conn, at):
    # A withdrawal on the first recurring Work build could leave an active schedule disarmed.
    rows = conn.execute(
        "SELECT w.work_ref,m.v,r.due_at AS run_at,d.due_at AS digest_at,r.state IS NOT 'armed' AS run_missing,"
        " (json_extract(m.v,'$.settings.report_at') IS NOT NULL AND d.state IS NOT 'armed') AS digest_missing"
        " FROM meta m JOIN work w ON w.work_ref=substr(m.k,?)"
        " LEFT JOIN due r ON r.due_key=?||':'||w.work_ref LEFT JOIN due d ON d.due_key=?||':'||w.work_ref"
        " WHERE m.k GLOB ? AND w.state='Active' AND json_extract(m.v,'$.paused')=0"
        " AND NOT EXISTS (SELECT 1 FROM meta WHERE k=?||w.project_ref)"
        " AND (run_missing OR digest_missing)",
        (len(PREFIX) + 1, RUN, DIGEST, PREFIX + "*", PROJECT_ARCHIVE_PREFIX)).fetchall()
    for row in rows:
        ref, state = row["work_ref"], json.loads(row["v"])
        schedule(conn, ref, state, at, run=row["run_missing"], digest=row["digest_missing"],
                 previous_run=row["run_at"], previous_digest=row["digest_at"])
        if row["run_missing"] and (state.get("active") or {}).get("launch"):
            save(conn, ref, state)


def valid_executor(core, conn, work, owner, at=None):
    return (owner == work["assignee_ref"] and len(json.loads(work["resource_scope_json"])) == 1
            and manage(core, conn, owner, work["project_ref"], at))


def require_executor(core, conn, work, state, at):
    if state["settings"]["temporary"] and not valid_executor(core, conn, work, state["owner"], at):
        raise ResultRefused("conflict", "临时工须由有权限的承办人运行，且只使用一个工作区。请编辑周期设置接手后再继续。",
                            en="A temporary run needs an authorized assignee and one workspace. Edit the recurring settings to take over before resuming.")


def configure(core, conn, actor, work, spec, at):
    ref, project = work["work_ref"], work["project_ref"]
    previous = read(conn, ref)
    if previous and isinstance(spec, dict) and set(spec) == {"close_cycle"}:
        active = previous.get("active") or {}
        cycle = spec["close_cycle"]
        if type(cycle) is not int or active.get("cycle") != cycle or active.get("temporary") or not active.get("overdue"):
            raise ResultRefused("conflict", "只能结束仍未交付的逾期轮次",
                                en="Only the current overdue run can be closed")
        clear_active(core, conn, ref, previous)
        save(conn, ref, previous)
        return previous
    run = digest = True
    if previous and isinstance(spec, dict) and set(spec) == {"paused"}:
        if type(spec["paused"]) is not bool:
            raise _invalid()
        state = {**previous, "paused": spec["paused"]}
        if not state["paused"]:
            require_executor(core, conn, work, state, at)
        if state["paused"] == previous["paused"]:
            return state
        active = state.get("active")
        if (state["paused"] and active and active.get("temporary") and not active.get("host_started")
                and not conn.execute("SELECT 1 FROM meta WHERE k=? AND json_extract(v,'$.status')='running'"
                                     " AND json_extract(v,'$.cycle')=? AND json_extract(v,'$._pid') IS NOT NULL",
                                     ("work.once:" + ref, active["cycle"])).fetchone()):
            state.pop("active", None)
    else:
        spec = settings(spec)
        old = previous["settings"] if previous else {}
        unit = spec["recipient"]
        # Forms round-trip saved recipients, including a legacy default or a former manager.
        # An unchanged address can fall back to the current manager, but a new address must be authorized.
        if unit and unit != old.get("recipient") and not core._can_manage_project(conn, unit, project, at):
            raise ResultRefused("forbidden", "汇报收件人须有该项目管理权",
                                en="Reports must go to a project manager")
        if unit or work["created_by"] == actor:
            spec["recipient"] = _manager(core, conn, work, unit or actor, at) or ""
        state = {**(previous or {"paused": False, "sequence": 0, "reported": 0}),
                 "settings": spec, "owner": actor}
        require_executor(core, conn, work, state, at)
        if previous and previous.get("active") and (
                spec["temporary"] != previous["settings"]["temporary"] or
                spec["temporary"] and previous["owner"] != actor):
            raise ResultRefused("busy", "请等本轮结束再换承办方式",
                                en="Wait for this run before changing the execution mode")
        zone_changed = spec["timezone"] != old.get("timezone")
        run = (spec.get("interval") != old.get("interval") or spec.get("at") != old.get("at")
               or (spec.get("at") is not None and zone_changed))
        digest = (spec.get("report_at") != old.get("report_at")
                  or (spec.get("report_at") is not None and zone_changed))
    schedule(conn, ref, state, at, run=run, digest=digest)
    save(conn, ref, state)
    return state


def _results(conn, ref, lower=0, limit=5, *, include_blocked=False, through=None):
    count = ", count(*) OVER () AS total" if through is not None else ""
    upper = " AND json_extract(e.payload_json,'$.cycle')<=?" if through is not None else ""
    bounds = (through,) if through is not None else ()
    rows = conn.execute(
        "SELECT s.sub_ref, s.created_at, substr(s.note,1,440) AS note, s.change_set_json,"
        " json_extract(e.payload_json,'$.cycle') AS cycle" + count +
        " FROM work_events e JOIN subs s ON s.sub_ref=json_extract(e.payload_json,'$.sub_ref')"
        " WHERE e.work_ref=? AND e.op='work.publish' AND json_extract(e.payload_json,'$.cycle')>?"
        " AND s.state<>'withdrawn'"
        " AND (? OR COALESCE(json_extract(e.payload_json,'$.cycle_blocked'),0)=0)" + upper +
        " ORDER BY e.seq DESC LIMIT ?", (ref, lower, include_blocked, *bounds, limit))
    results = []
    for row in rows:
        result = dict(row)
        files = json.loads(result.pop("change_set_json"))
        result["files"] = files[:4]
        result["omitted_files"] = max(0, len(files) - len(result["files"]))
        results.append(result)
    return results


def previous_success(conn, ref):
    return next(iter(_results(conn, ref, limit=1)), None)


def _cycle_letter(core, conn, work, unit, cycle, at, *, handover=None):
    ref = work["work_ref"]
    zh = core._locale_of(core._config(), unit) == "zh"
    last = previous_success(conn, ref)
    context = f"\n{last['sub_ref']} · {last['note']}" if last else ""
    body = (f"{ref} 第 {cycle} 轮。{work['objective']}\n用 office_work_publish(cycle={cycle}) 留下本轮结果，"
            f"需要经理处理时加 issue=true。{context}" if zh else
            f"{ref} run {cycle}. {work['objective']}\nSave the result with office_work_publish(cycle={cycle});"
            f" use issue=true when the manager needs to act.{context}")
    _letter(core, conn, ref, unit, TICK, cycle if handover is None else f"handover:{handover}:{cycle}",
            f"{'周期 Work' if zh else 'Recurring Work'} · {ref}", body,
            "完成本轮巡检" if zh else "Complete this scheduled run", at)


def handover_cycle(core, conn, work, state, unit, generation, at):
    active = state.get("active") or {}
    if active.get("assignee") != unit or active.get("temporary"):
        return
    cycle = active["cycle"]
    pending = conn.execute(
        "SELECT 1 FROM letters l JOIN letter_states s USING(letter_id)"
        " WHERE s.box=? AND l.from_actor=? AND s.state='delivered' AND s.accepted_at IS NULL"
        " AND json_valid(l.meta_json) AND json_extract(l.meta_json,'$.work_ref')=?"
        " AND json_extract(l.meta_json,'$.system')=? AND json_extract(l.meta_json,'$.fact_key') LIKE ?",
        (unit, core.SYSTEM_MAIL_SENDER, work["work_ref"], TICK, f"%:{cycle}")).fetchone()
    if not pending:
        core._archive_work_notices(conn, work["work_ref"], TICK, box=unit)
        _cycle_letter(core, conn, work, unit, cycle, at, handover=generation)


def _view(state, next_at):
    active = state.get("active") or {}
    return {"settings": state["settings"], "paused": state["paused"],
            "active": active.get("cycle"), "overdue": bool(active.get("overdue")),
            "next_at": None if state["paused"] else next_at}


def list_view(conn, items):
    rows = conn.execute(
        "SELECT m.k,m.v,d.due_at FROM meta m LEFT JOIN due d"
        " ON d.due_key=?||substr(m.k,?) AND d.state='armed'"
        " WHERE m.k IN (SELECT value FROM json_each(?))",
        (RUN + ":", len(PREFIX) + 1, json.dumps([PREFIX + item["work_ref"] for item in items])))
    by_ref = {row["k"][len(PREFIX):]: _view(json.loads(row["v"]), row["due_at"]) for row in rows}
    for item in items:
        item["recurrence"] = by_ref[item["work_ref"]]


def view(conn, ref, state):
    row = due.get(conn, due.due_key(RUN, ref))
    return {**_view(state, row["due_at"] if row and row["state"] == "armed" else None),
            "recent": _results(conn, ref, include_blocked=True),
            "last_issue": state.get("last_issue"),
            **({"issue_sub_ref": state["issue_sub_ref"]} if state.get("issue_sub_ref") else {})}


def _report(core, conn, work, state, at):
    ref, after = work["work_ref"], state["reported"]
    count = state.get("unreported", 0)
    if not count:
        return
    results = _results(conn, ref, after)
    if not results:
        return
    unit = _recipient(core, conn, work, state, at)
    if not unit:
        return
    cutoff = results[0]["cycle"]
    letter = _send_digest(core, conn, ref, unit, after, cutoff, at, results, count)
    state.update(reported=cutoff, unreported=0)
    return {"letter_id": letter, "boxes": [unit]}


def _send_digest(core, conn, ref, unit, lower, cutoff, at, results, count, *, withdrawn=None):
    zh = core._locale_of(core._config(), unit) == "zh"
    lines = []
    occurrence = f"{lower}-{cutoff}"
    if withdrawn:
        lines.append(f"{withdrawn} 已撤回。" if zh else f"{withdrawn} was withdrawn.")
        occurrence = f"withdraw:{withdrawn}:{occurrence}"
    lines.append(f"{ref} 已完成 {count} 轮。读后无需回信。全部记录在原 Work。"
                 if zh else f"{ref} completed {count} runs. No reply is needed. The Work holds the full record.")
    for result in reversed(results):
        lines.append(f"{result['sub_ref']} · {result['note']}")
        lines.extend(_evidence(result["sub_ref"], result["files"], result["omitted_files"], zh))
    return _letter(core, conn, ref, unit, REPORT, occurrence,
                   f"{'周期 Work 汇总' if zh else 'Recurring Work digest'} · {ref}", "\n".join(lines),
                   "查看汇总结论，有待办再处理" if zh else "Read the digest and act on any outstanding issue", at)


def _has_legacy_digest(ref, body):
    return re.search(
        rf"\n\n{re.escape(ref)} (?:completed \d+ runs\. Read the recent results below; no reply is needed\. "
        r"The Work holds the full record\.|已完成 \d+ 轮。请看近期结果，读后无需回信。全部记录在原 Work。)\n",
        body) is not None


def _digest_bounds(core, conn, ref, occurrence):
    lower, sep, cutoff = occurrence.partition("-")
    if sep:
        return int(lower), int(cutoff)
    # Older keys stored only their cutoff. A signed-off combined digest also closes a range.
    cutoff = int(occurrence)
    previous = conn.execute(
        "SELECT json_extract(meta_json,'$.fact_key') FROM letters"
        " WHERE from_actor=? AND json_valid(meta_json) AND json_extract(meta_json,'$.work_ref')=?"
        " AND json_extract(meta_json,'$.system')=?", (core.SYSTEM_MAIL_SENDER, ref, REPORT))
    cutoffs = (int(row[0].rsplit(":", 1)[-1].rsplit("-", 1)[-1]) for row in previous)
    lower = max((value for value in cutoffs if value < cutoff), default=0)
    issues = conn.execute(
        "SELECT l.body,json_extract(e.payload_json,'$.cycle') AS cycle FROM letters l"
        " JOIN work_events e ON e.work_ref=? AND e.op='work.publish'"
        " AND json_extract(e.payload_json,'$.sub_ref')=json_extract(l.meta_json,'$.sub_ref')"
        " WHERE l.from_actor=? AND json_extract(l.meta_json,'$.system')=?"
        " AND json_extract(l.meta_json,'$.work_ref')=? AND cycle>? AND cycle<?"
        " AND EXISTS (SELECT 1 FROM letter_states s WHERE s.letter_id=l.letter_id AND s.accepted_at IS NOT NULL)",
        (ref, core.SYSTEM_MAIL_SENDER, ISSUE, ref, lower, cutoff))
    return max((row["cycle"] for row in issues if _has_legacy_digest(ref, row["body"])), default=lower), cutoff


def _hold_digest(state, lower, cutoff, withdrawn=None, *, source=None):
    item = [lower, withdrawn]
    if source:
        item.append(source)
    state.setdefault("pending_digests", {})[str(cutoff)] = item


def _send_pending_digests(core, conn, work, state, at):
    pending = state.get("pending_digests")
    if not pending or not (unit := _recipient(core, conn, work, state, at)):
        return
    ref = work["work_ref"]
    for end, (lower, withdrawn, *legacy) in list(pending.items()):
        if legacy:
            [source] = legacy
            if conn.execute("SELECT 1 FROM letter_states WHERE letter_id=? AND accepted_at IS NOT NULL",
                            (source,)).fetchone():
                del pending[end]
                continue
            if conn.execute("SELECT 1 FROM round_ref WHERE ref=? AND ref_state='active'", (source,)).fetchone():
                continue
            if state.get("issue_notice") == source:
                state["issue_notice"] = _send_issue(core, conn, work, state, f"separate:{source}", at, unit, False)
                _archive_notice(conn, source)
        cutoff = int(end)
        results = _results(conn, ref, lower, through=cutoff)
        if results or withdrawn:
            count = results[0]["total"] if results else 0
            _send_digest(core, conn, ref, unit, lower, cutoff, at, results, count, withdrawn=withdrawn)
        del pending[end]
    if not pending:
        state.pop("pending_digests")
    return True


def _manager(core, conn, work, requested, at):
    project = work["project_ref"]
    seats = {grant["subject_ref"] for grant in core._project_grants(conn, project, at)}
    managers = sorted(seats - set(core._archived_recipients(conn, seats)))
    if requested in managers:
        return requested
    people = responsible_people(conn, managers)
    who = next((position for position in managers if people[position] == requested), None) if requested else None
    if who:
        return who
    owner = conn.execute("SELECT owner_ref FROM projects WHERE project_ref=?", (project,)).fetchone()
    return owner[0] if owner and owner[0] in managers else next(iter(managers), None)


def _recipient(core, conn, work, state, at):
    return _manager(core, conn, work, state["settings"]["recipient"], at)


def _evidence(sub_ref, files, omitted, zh):
    lines = ["office_work_read(" + json.dumps({"sub_ref": sub_ref, "path": file["ref"]},
             ensure_ascii=False) + ")" for file in files if file.get("op") != "delete"]
    if omitted:
        lines.append((f"另有 {omitted} 份成果，按提交号查清单。 " if zh else
                      f"{omitted} more artifacts; open the manifest for this submission. ") +
                     "office_work_get(" + json.dumps({"work_ref": sub_ref.rsplit("/", 1)[0],
                                                     "material": "*", "source": sub_ref}) + ")")
    return lines


def compatible_version(conn, work, initial):
    """A run stays valid until its goal or owner changes. Materials, reviewer and schedule may change under it."""
    if type(initial) is not int or not 1 <= initial <= work["version"]:
        return False
    return not conn.execute(
        "SELECT 1 FROM work_events WHERE work_ref=? AND version_after>?"
        " AND op NOT IN ('work.schedule','work.references','work.reviewer') LIMIT 1",
        (work["work_ref"], initial)).fetchone()


def started(conn, ref, state, at):
    active = state["active"]
    active.pop("launch", None)
    next_at = active.pop("next_at", at)
    if state["paused"]:
        due.clear(conn, RUN, ref, now_ts=at)
    else:
        when = _next(state["settings"], at, "at") if next_at <= at else next_at
        due.arm(conn, RUN, ref, when, now_ts=at)
    save(conn, ref, state)


def admit_host(conn, ref, cycle):
    state = read(conn, ref)
    active = (state or {}).get("active") or {}
    if not state or state["paused"] or active.get("cycle") != cycle:
        return False
    active["host_started"] = True
    save(conn, ref, state)
    return True


def check_result(conn, work, cycle, *, temporary, final, issue):
    if cycle is None and issue is False and not final:
        return
    state = read(conn, work["work_ref"])
    active = (state or {}).get("active") or {}
    if type(issue) is not bool or (cycle is not None and
            (type(cycle) is not int or active.get("cycle") != cycle or
             active.get("temporary") != temporary or active.get("assignee") != work["assignee_ref"] or final)):
        raise ResultRefused("conflict", "本轮已结束、改派或不接受这次交付",
                            en="This recurring run ended, changed assignee or cannot accept this result")
    if issue and cycle is None:
        raise _invalid()
    if final and active:
        raise ResultRefused("conflict", "请先结束当前周期轮次", en="Finish the current recurring run first")


def completed(core, conn, work, cycle, sub_ref, note, issue, at, *, blocked=False):
    ref = work["work_ref"]
    state = read(conn, ref)
    if not issue:
        _clear_issue(conn, ref, state)
    state["unreported"] = state.get("unreported", 0) + (not blocked)
    sent, kind = None, ISSUE
    if issue:
        reason = "assistant_blocked" if blocked else note[:600]
        sent = _issue(core, conn, work, state, cycle, reason, at, sub_ref=sub_ref,
                      report=note if blocked else None)
    clear_active(core, conn, ref, state)
    _send_pending_digests(core, conn, work, state, at)
    if state["unreported"] >= state["settings"].get("report_every", float("inf")):
        report_notice = _report(core, conn, work, state, at)
        if not sent:
            sent, kind = report_notice, REPORT
    save(conn, ref, state)
    return (sent, kind) if sent else None


def _issue_route(core, conn, work, at, manager):
    if manager:
        return manager, False
    from delivery.coord import supervision_route
    boxes, fallback = supervision_route(core, conn, work["project_ref"], at, operator=core._request_user())
    return (boxes[0], True) if fallback and boxes else (None, False)


def _send_issue(core, conn, work, state, occurrence, at, unit, fallback, *, overdue=None):
    if not unit:
        return None
    ref, project = work["work_ref"], work["project_ref"]
    zh = core._locale_of(core._config(), unit) == "zh"
    if fallback:
        title = f"{'周期 Work 需恢复管理授权' if zh else 'Recurring Work needs a manager'} · {project}"
        need = "恢复该项目的管理授权" if zh else "Restore project management access"
        return _letter(core, conn, ref, unit, ISSUE, f"supervision:{occurrence}", title,
                       f"{project} · {need}", need, at)
    if overdue is not None:
        need = ("确认助理已停止后可结束本轮，或让助理补交" if zh else
                "Have the assistant submit, or close this run after checking that the assistant stopped")
        title = f"{'周期 Work 未交付' if zh else 'Recurring Work overdue'} · {ref}"
        return _letter(core, conn, ref, unit, ISSUE, occurrence, title,
                       f"{ref} · {'轮次' if zh else 'Run'} {overdue}\n{need}", need, at)
    lines = [f"{ref} · {state['last_issue']}"]
    if report := state.get("issue_report"):
        lines.append(("助理说明 " if zh else "Assistant reported ") + report)
    if sub_ref := state.get("issue_sub_ref"):
        row = conn.execute("SELECT change_set_json FROM subs WHERE sub_ref=?", (sub_ref,)).fetchone()
        files = json.loads(row["change_set_json"]) if row else []
        lines.extend(_evidence(sub_ref, files[:3], max(0, len(files) - 3), zh))
    title = f"{'周期 Work 异常' if zh else 'Recurring Work issue'} · {ref}"
    return _letter(core, conn, ref, unit, ISSUE, occurrence, title, "\n".join(lines),
                   "处理异常" if zh else "Handle the issue", at, sub_ref=sub_ref)


def _notify_overdue(core, conn, work, state, at):
    active = state["active"]
    cycle = active["cycle"]
    unit, fallback = _issue_route(core, conn, work, at, _recipient(core, conn, work, state, at))
    active["overdue"] = _send_issue(core, conn, work, state, f"overdue:{cycle}", at, unit, fallback, overdue=cycle) or True
    save(conn, work["work_ref"], state)


def _issue(core, conn, work, state, cycle, reason, at, *, sub_ref=None, report=None):
    ref = work["work_ref"]
    signature = hashlib.sha256(json.dumps([reason, report or ""], ensure_ascii=False).encode()).hexdigest()
    previous = _current_issue(conn, ref, state)
    changed = signature != state.get("issue_signature")
    state.update(last_issue=reason, issue_signature=signature, issue_sub_ref=sub_ref, issue_report=(report or "")[:600])
    unit, fallback = _issue_route(core, conn, work, at, _recipient(core, conn, work, state, at))
    if not (changed or not previous):
        if unit and conn.execute(
                "SELECT 1 FROM letter_states WHERE letter_id=? AND box=? AND state_reason IS NOT 'obsolete'",
                (previous, unit)).fetchone():
            return {"letter_id": previous, "boxes": [unit]}
        return
    state.pop("issue_digest", None)
    _archive_notice(conn, previous)
    letter = _send_issue(core, conn, work, state, cycle, at, unit, fallback)
    state["issue_notice"] = letter
    if letter:
        return {"letter_id": letter, "boxes": [unit]}


def failed(core, conn, ref, cycle, reason, at, *, report=None):
    state = read(conn, ref)
    if not state or (state.get("active") or {}).get("cycle") != cycle:
        return
    work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
    if _pause_invalid_executor(core, conn, work, state, at):
        return
    if state["active"].get("launch"):
        started(conn, ref, state, at)
    clear_active(core, conn, ref, state)
    if work["state"] == "Active":
        from work_flow import _bump
        reason = str(reason)[:1200]
        _bump(conn, work, "work.cycle_failed", {"cycle": cycle, "reason": reason, "report": (report or "")[:600]},
              core.SYSTEM_MAIL_SENDER, core._now(at), f"cycle-failed:{cycle}", {})
        _issue(core, conn, work, state, cycle, reason, at, report=report)
    save(conn, ref, state)


def withdrawn(core, conn, work, sub_ref, at, *, resumed=False):
    ref = work["work_ref"]
    state = read(conn, ref)
    if not state:
        return
    if resumed:
        schedule(conn, ref, state, at)
    payload = conn.execute(
        "SELECT payload_json FROM work_events WHERE work_ref=? AND op='work.publish'"
        " AND json_extract(payload_json,'$.sub_ref')=? LIMIT 1", (ref, sub_ref)).fetchone()
    cycle = None
    if payload:
        event = json.loads(payload["payload_json"])
        if not event.get("cycle_blocked"):
            cycle = event.get("cycle")
        if cycle is not None and cycle > state["reported"]:
            state["unreported"] = max(0, state.get("unreported", 0) - 1)
        if event.get("issue"):
            _clear_issue(conn, ref, state, sub_ref=sub_ref)
    # Replace only unread copies. A digest keeps all surviving results in its original range.
    pending = conn.execute(
        "SELECT l.letter_id,l.subject,l.need,l.meta_json,s.box FROM letters l JOIN letter_states s USING(letter_id)"
        " WHERE l.from_actor=? AND s.state='delivered' AND s.accepted_at IS NULL"
        " AND json_extract(l.meta_json,'$.work_ref')=?"
        " AND ((json_extract(l.meta_json,'$.system')=? AND instr(l.body, ?)>0)"
        " OR (json_extract(l.meta_json,'$.system')=? AND ? IS NOT NULL))",
        (core.SYSTEM_MAIL_SENDER, ref, TICK, sub_ref + " · ", REPORT, cycle)).fetchall()
    for row in pending:
        meta = json.loads(row["meta_json"])
        occurrence = meta["fact_key"].rsplit(":", 1)[-1]
        if meta["system"] == REPORT:
            lower, cutoff = _digest_bounds(core, conn, ref, occurrence)
            if not lower < cycle <= cutoff:
                continue
            _hold_digest(state, lower, cutoff, sub_ref)
            _retire(conn, row)
            continue
        _retire(conn, row)
        active_cycle = (state.get("active") or {}).get("cycle")
        if str(active_cycle) != occurrence:
            continue
        box = row["box"]
        zh = core._locale_of(core._config(), box) == "zh"
        text = (f"{sub_ref} 已撤回。请按 {ref} 当前记录继续。使用 office_work_publish(cycle={active_cycle}) 交当前轮次。"
                if zh else f"{sub_ref} was withdrawn. Use the current record on {ref}. "
                           f"Submit this run with office_work_publish(cycle={active_cycle}).")
        _letter(core, conn, ref, box, TICK, f"withdraw:{sub_ref}:{occurrence}", row["subject"], text, row["need"], at)
    _send_pending_digests(core, conn, work, state, at)
    save(conn, ref, state)


def _retire(conn, row):
    conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                 " WHERE letter_id=? AND box=?", (row["letter_id"], row["box"]))


def _current_issue(conn, ref, state):
    if "issue_notice" not in state and state.get("issue_signature"):
        # Earlier builds kept only the signature. Recover the latest notice for that reason.
        heading = f"{ref} · {state['last_issue']}"
        row = conn.execute(
            "SELECT letter_id FROM letters WHERE json_valid(meta_json) AND json_extract(meta_json,'$.work_ref')=?"
            " AND json_extract(meta_json,'$.system')=? AND (body=? OR substr(body,1,?)=?) ORDER BY rowid DESC LIMIT 1",
            (ref, ISSUE, heading, len(heading) + 1, heading + "\n")).fetchone()
        state["issue_notice"] = row[0] if row else None
    return state.get("issue_notice")


def _archive_notice(conn, letter_id):
    if isinstance(letter_id, str):
        conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                     " WHERE letter_id=? AND state_reason IS NOT 'obsolete'", (letter_id,))


def _clear_issue(conn, ref, state, *, sub_ref=None):
    notice = _current_issue(conn, ref, state)
    if sub_ref and state.get("issue_sub_ref") != sub_ref:
        if "issue_sub_ref" in state or not conn.execute(
                "SELECT 1 FROM letters WHERE letter_id=? AND json_extract(meta_json,'$.sub_ref')=?",
                (notice, sub_ref)).fetchone():
            return
    _archive_notice(conn, notice)
    for field in ("issue_notice", "issue_signature", "last_issue", "issue_sub_ref", "issue_report", "issue_digest"):
        state.pop(field, None)


def restore_pending_digests(core, conn, at, refs=None):
    """Separate unread digests left inside issue letters by the earlier 4.1 candidate."""
    scope, args = "", (PREFIX, PREFIX + "*", PROJECT_ARCHIVE_PREFIX)
    if refs is not None:
        if not refs:
            return
        scope = (" AND w.work_ref IN (SELECT json_extract(meta_json,'$.work_ref') FROM letters"
                 " WHERE letter_id IN (SELECT value FROM json_each(?)) AND from_actor=?"
                 " AND json_extract(meta_json,'$.system')=?)")
        args += (json.dumps(refs), core.SYSTEM_MAIL_SENDER, ISSUE)
    rows = conn.execute(
        "SELECT w.work_ref,w.project_ref,m.v FROM meta m JOIN work w ON m.k=?||w.work_ref"
        " WHERE m.k GLOB ? AND w.state='Active' AND (json_type(m.v,'$.issue_digest')='array'"
        " OR json_type(m.v,'$.pending_digests')='object')"
        " AND NOT EXISTS (SELECT 1 FROM meta WHERE k=?||w.project_ref)" + scope, args).fetchall()
    for work in rows:
        state = json.loads(work["v"])
        ref = work["work_ref"]
        if digest := state.pop("issue_digest", None):
            notice = state.get("issue_notice")
            pending = conn.execute("SELECT l.body FROM letters l JOIN letter_states s USING(letter_id)"
                                   " WHERE l.letter_id=? AND s.state='delivered' AND s.accepted_at IS NULL",
                                   (notice,)).fetchone()
            if pending and _has_legacy_digest(ref, pending["body"]):
                lower, cutoff, _ = digest
                _hold_digest(state, lower, cutoff, source=notice)
        sent = _send_pending_digests(core, conn, work, state, at)
        if digest or sent:
            save(conn, ref, state)


def retarget_pending(core, conn, at, *, project=None, work_ref=None, handover=None):
    # A pending copy can move intact. Accepted copies are history, so open issues can receive a fresh copy.
    if not conn.execute("SELECT 1 FROM meta WHERE k GLOB ? LIMIT 1", (PREFIX + "*",)).fetchone():
        return
    # Recover issues recorded by earlier builds while there was nobody to notify.
    unreported = conn.execute(
        "SELECT w.work_ref,w.project_ref,m.v FROM work w JOIN meta m ON m.k=?||w.work_ref"
        " WHERE w.state='Active' AND ((json_extract(m.v,'$.paused')=1"
        " AND json_extract(m.v,'$.last_issue')='executor_no_longer_authorized'"
        " AND json_extract(m.v,'$.issue_notice') IS NULL) OR json_type(m.v,'$.active.overdue')='true'"
        " OR json_type(m.v,'$.pending_digests')='object')"
        " AND (? IS NULL OR w.project_ref=?) AND (? IS NULL OR w.work_ref=?)",
        (PREFIX, project, project, work_ref, work_ref)).fetchall()
    for row in unreported:
        ref, state = row["work_ref"], json.loads(row["v"])
        sent_digest = _send_pending_digests(core, conn, row, state, at)
        if (state.get("active") or {}).get("overdue") is True:
            _notify_overdue(core, conn, row, state, at)
        elif (state["paused"] and state.get("last_issue") == "executor_no_longer_authorized"
              and not state.get("issue_notice")):
            _issue(core, conn, row, state, f"executor:{state['sequence']}", state["last_issue"], at)
            save(conn, ref, state)
        elif sent_digest:
            save(conn, ref, state)
    pending = conn.execute(
        "SELECT l.letter_id,l.subject,l.body,l.need,l.meta_json,s.box,s.accepted_at,s.state,w.work_ref,w.project_ref,m.v"
        " FROM letters l JOIN letter_states s USING(letter_id)"
        " JOIN work w ON w.work_ref=(CASE WHEN json_valid(l.meta_json) THEN json_extract(l.meta_json,'$.work_ref') END)"
        " JOIN meta m ON m.k=?||w.work_ref"
        " WHERE l.from_actor=? AND json_valid(l.meta_json) AND ((s.state='delivered' AND s.accepted_at IS NULL) OR"
        " (json_extract(l.meta_json,'$.system')=? AND s.state_reason IS NOT 'obsolete'"
        " AND (l.letter_id IN (json_extract(m.v,'$.active.overdue'),json_extract(m.v,'$.issue_notice'))"
        " OR (json_type(m.v,'$.issue_notice') IS NULL AND json_extract(m.v,'$.issue_signature') IS NOT NULL))))"
        " AND json_extract(l.meta_json,'$.system') IN (?,?)"
        " AND (? IS NULL OR w.project_ref=?) AND (? IS NULL OR w.work_ref=?)",
        (PREFIX, core.SYSTEM_MAIL_SENDER, ISSUE, REPORT, ISSUE, project, project, work_ref, work_ref)).fetchall()
    routes = {}
    for row in pending:
        ref, letter = row["work_ref"], row["letter_id"]
        if ref not in routes:
            state = json.loads(row["v"])
            routes[ref] = (_recipient(core, conn, row, state, at), state)
        target, state = routes[ref]
        meta = json.loads(row["meta_json"])
        active = state.get("active") or {}
        issue_state, field = (active, "overdue") if active.get("overdue") == letter else (state, "issue_notice")
        open_issue = issue_state.get(field) == letter or (field == "issue_notice" and _current_issue(conn, ref, state) == letter)
        if meta["system"] == ISSUE and not open_issue:
            continue
        fallback = redaction_changed = False
        if open_issue:
            target, fallback = _issue_route(core, conn, row, at, target)
            redaction_changed = fallback != supervision_notice(meta["fact_key"])
        if not target:
            continue
        consumed = row["accepted_at"] is not None or row["state"] != "delivered"
        same_box = target == row["box"]
        newer_evidence = (field == "issue_notice" and not fallback and "issue_sub_ref" in state
                          and state["issue_sub_ref"] != meta.get("sub_ref"))
        handover_due = open_issue and handover == target and (consumed or newer_evidence)
        if (consumed and not open_issue) or (same_box and not (redaction_changed or handover_due)):
            continue
        _retire(conn, row)
        prior = conn.execute("SELECT accepted_at,state_reason FROM letter_states WHERE letter_id=? AND box=?",
                             (row["letter_id"], target)).fetchone()
        reopen = not same_box and prior and prior["accepted_at"] is None and prior["state_reason"] == "obsolete"
        if open_issue and (redaction_changed or newer_evidence or prior and not reopen):
            if field == "overdue" or redaction_changed or "issue_sub_ref" in state:
                overdue = active["cycle"] if field == "overdue" else None
                if overdue is None:
                    state.setdefault("issue_sub_ref", meta.get("sub_ref"))
                    state.pop("issue_digest", None)
                issue_state[field] = _send_issue(core, conn, row, state, f"handover:{letter}", at, target, fallback,
                                                  overdue=overdue)
            else:
                issue_state[field] = _letter(core, conn, ref, target, ISSUE, f"handover:{letter}",
                                             row["subject"], row["body"], row["need"], at, sub_ref=meta.get("sub_ref"))
            save(conn, ref, state)
        elif reopen:
            conn.execute("UPDATE letter_states SET state='delivered',state_reason=NULL"
                         " WHERE letter_id=? AND box=?", (row["letter_id"], target))
            core._arm_batch_due(conn, [{"box": target}], touched=[target], now_ts=at, need=row["need"])
        elif not prior:
            core.system_letter(letter_id=row["letter_id"], boxes=[target], kind=meta["system"], fact_key=meta["fact_key"],
                               work_ref=row["work_ref"], sub_ref=meta.get("sub_ref"), subject=row["subject"],
                               body=row["body"], need=row["need"], conn=conn, now_ts=at)


def clear_active(core, conn, ref, state):
    _archive_notice(conn, (state.pop("active", None) or {}).get("overdue"))
    core._archive_work_notices(conn, ref, TICK)


def end(core, conn, ref, state, at):
    state["paused"] = True
    state.pop("pending_digests", None)
    clear_active(core, conn, ref, state)
    _clear_issue(conn, ref, state)
    save(conn, ref, state)
    due.clear(conn, RUN, ref, now_ts=at)
    due.clear(conn, DIGEST, ref, now_ts=at)
    core._archive_work_notices(conn, ref, TICK, REPORT, ISSUE, unaccepted_only=True)


def _pause_invalid_executor(core, conn, work, state, at):
    active = state.get("active")
    if (not state["settings"]["temporary"] or active and not active.get("launch")
            or valid_executor(core, conn, work, state["owner"], at)):
        return False
    state["paused"] = True
    clear_active(core, conn, work["work_ref"], state)
    schedule(conn, work["work_ref"], state, at)
    _issue(core, conn, work, state, f"executor:{state['sequence']}", "executor_no_longer_authorized", at)
    save(conn, work["work_ref"], state)
    return True


class Deadline(Handler):
    def __init__(self, core):
        self.core = core

    def apply(self, conn, row, facts, at):
        current = due.get(conn, row["due_key"])
        if (not current or current["version"] != row["version"] or current["state"] != "armed"
                or current["due_at"] > at):
            return {"decision": "stale"}
        ref, kind = row["subject_ref"], row["kind"]
        state = read(conn, ref)
        work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
        if not state or not work or work["state"] != "Active" or conn.execute(
                "SELECT 1 FROM meta WHERE k=?", (PROJECT_ARCHIVE_PREFIX + work["project_ref"],)).fetchone():
            due.clear(conn, kind, ref, now_ts=at)
            return {"decision": "inactive"}
        spec, active = state["settings"], state.get("active")
        if kind == DIGEST:
            if state["paused"] or not spec.get("report_at"):
                due.clear(conn, kind, ref, now_ts=at)
            else:
                _report(self.core, conn, work, state, at)
                save(conn, ref, state)
                due.arm(conn, kind, ref, _next(spec, at, "report_at"), now_ts=at)
            return {"decision": "digest"}
        if state["paused"]:
            due.clear(conn, kind, ref, now_ts=at)
            return {"decision": "paused"}
        if _pause_invalid_executor(self.core, conn, work, state, at):
            return {"decision": "paused"}
        if active and active.get("launch"):
            due.arm(conn, kind, ref, at + 15, now_ts=at)
            return {"decision": "launch", "action": {"kind": "work_cycle_start", "work_ref": ref,
                                                     "cycle": active["cycle"]}}
        if "at" in spec:
            later = _next(spec, at, "at")
        else:
            interval = spec["interval"]
            later = current["due_at"] + (int((at - current["due_at"]) // interval) + 1) * interval
        due.arm(conn, kind, ref, later, now_ts=at)
        if active and not active["temporary"] and not isinstance(active.get("overdue"), str):
            _notify_overdue(self.core, conn, work, state, at)
        from work_runnable import _open_dependencies
        if active or work["waiting_json"] or _open_dependencies(conn, [ref]).get(ref):
            return {"decision": "waiting"}
        cycle = state["sequence"] + 1
        unit = work["assignee_ref"]
        active = {"cycle": cycle, "assignee": unit, "temporary": spec["temporary"]}
        state.update(sequence=cycle, active=active)
        if spec["temporary"]:
            active["launch"] = True
            active["next_at"] = later
            due.arm(conn, kind, ref, at + 15, now_ts=at)
            action = {"kind": "work_cycle_start", "work_ref": ref, "cycle": cycle}
        else:
            _cycle_letter(self.core, conn, work, unit, cycle, at)
            action = None
        save(conn, ref, state)
        return {"decision": "started", "action": action}
