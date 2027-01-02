"""Work that repeats by the clock: each round is an ordinary round, opened when its time comes."""
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from delivery import due
from delivery.worker import Handler
from lib import once_hosts
from work_result import ResultRefused
from storage import PROJECT_ARCHIVE_PREFIX

PREFIX = "work.schedule:"
ROUND = "work_round"
DIGEST = "work_digest"
REPORT = "work.digest"
ISSUE = "work.cycle_issue"
TEMPORARY = "temporary"
OVERDUE, FAILED, FOUND = "overdue", "failed", "issue"
LAUNCH_RETRY = 15


def temporary_worker(assignee):
    """What follows `temporary` (a host, model and thinking level, usually nothing), or None for anyone else."""
    words = assignee.split() if isinstance(assignee, str) else []
    return words[1:] if words[:1] == [TEMPORARY] else None


def read(conn, ref):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (PREFIX + ref,)).fetchone()
    return json.loads(row[0]) if row else None


def save(conn, ref, state):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (PREFIX + ref, json.dumps(state, ensure_ascii=False)))


def manage(core, conn, actor, project):
    if core._can_manage_project(conn, actor, project):
        return True
    if not core._runs_office(conn, actor):
        return False
    row = conn.execute("SELECT visibility FROM projects WHERE project_ref=?", (project,)).fetchone()
    return bool(row and row["visibility"] != "private")


# --------------------------------------------------------------------------- settings

def _invalid():
    return ResultRefused(
        "invalid_request", "定时设置不对。写法：{interval:秒} 或 {at:{time:'HH:mm',days:[0..6]},timezone}，"
        "可加 report_every 或 report_at、recipient。谁来做写在 assignee。停到某天写 {paused:true,until:'年-月-日'}，要比现在晚",
        en="That recurrence is not valid. Write {interval:seconds} or {at:{time:'HH:mm',days:[0..6]},timezone},"
        " optionally with report_every or report_at, recipient. Who does it goes in assignee."
        " To pause until a day, write {paused:true,until:'YYYY-MM-DD'}, later than now", field="recurrence")


def _clock(value):
    if not isinstance(value, dict) or not {"time"} <= set(value) <= {"time", "days"}:
        raise _invalid()
    try:
        hour, minute = (int(part) for part in value["time"].split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise _invalid() from None
    days = value.get("days", list(range(7)))
    if not isinstance(days, list) or not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
        raise _invalid()
    return {"time": f"{hour:02}:{minute:02}", "days": sorted(set(days))}


def _moment(value, zone, at):
    """A day, or a day and time, still to come."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise _invalid() from None
    moment = (moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo(zone))).timestamp()
    if moment <= at:
        raise _invalid()
    return moment


def local_zone():
    """The time zone this Mac is set to: the one a person means by nine in the morning."""
    name = str(Path("/etc/localtime").resolve()).partition("zoneinfo/")[2]
    try:
        return ZoneInfo(name).key
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"


def switches(spec):
    """Whether this pauses, resumes, skips a round or stops, rather than gives settings."""
    if not isinstance(spec, dict):
        raise _invalid()
    if not spec.keys() & {"paused", "skip_round", "stop"}:
        return False
    if spec.keys() == {"paused", "until"} and spec["paused"] is True:
        return True
    if len(spec) != 1 or type(next(iter(spec.values()))) is not bool or spec.get("skip_round") is False or spec.get("stop") is False:
        raise _invalid()
    return True


def by_temporary(state, assignee):
    """Whether the rounds go to a temporary worker. Left out, whoever does them now keeps them."""
    return (temporary_worker(assignee) is not None
            or assignee is None and bool(state and state["settings"]["temporary"]))


def settings(spec, state=None, assignee=None):
    """What a caller asks for. Who does the rounds comes from the Work's assignee, not from here."""
    if not isinstance(spec, dict) or spec.keys() - {"interval", "at", "timezone", "report_every", "report_at", "recipient"}:
        raise _invalid()
    interval, at = spec.get("interval"), spec.get("at")
    if (interval is None) == (at is None) or interval is not None and (type(interval) is not int or not 1 <= interval <= 365 * 86400):
        raise _invalid()
    zone = spec.get("timezone") or local_zone()
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise _invalid() from None
    every, report_at, recipient = spec.get("report_every"), spec.get("report_at"), spec.get("recipient", "")
    if every is not None and (report_at is not None or type(every) is not int or every < 1) or not isinstance(recipient, str):
        raise _invalid()
    temporary = by_temporary(state, assignee)
    worker = (" ".join(temporary_worker(assignee)) if assignee is not None else state["settings"].get("worker", "")) if temporary else ""
    if worker:
        once_hosts.pick(worker.split())
    return {**({"at": _clock(at)} if at is not None else {"interval": interval}), "timezone": zone,
            "temporary": temporary, **({"worker": worker} if worker else {}),
            "recipient": recipient.strip().removeprefix("@"),
            **({"report_every": every} if every else {}),
            **({"report_at": _clock(report_at)} if report_at is not None else {})}


def sender(core, conn, work, state, actor):
    """Who answers for the temporary worker: whoever sends it out now, or `actor` once they no longer can."""
    owner = state and state["settings"]["temporary"] and state["owner"]
    stays = owner and owner == work["assignee_ref"] and manage(core, conn, owner, work["project_ref"]) and conn.execute(
        "SELECT 1 FROM bindings WHERE actor=? AND state='active' AND revoked_at IS NULL", (owner,)).fetchone()
    return owner if stays else actor


def require_executor(core, conn, work, state):
    if state["settings"]["temporary"] and not (
            state["owner"] == work["assignee_ref"] and len(json.loads(work["resource_scope_json"])) == 1
            and manage(core, conn, state["owner"], work["project_ref"])):
        raise ResultRefused("conflict", "临时工须由有权限的人派出，且只用一个项目文件夹。用 action=schedule 重新设一次就由你接手",
                            en="A temporary worker needs someone with authority to send it and one project folder."
                               " Set the schedule again with action=schedule to take it over")


def configure(core, conn, actor, work, spec, at, *, owner=None, assignee=None):
    """Put a Work on the clock, or change, pause, resume or end its schedule. `owner` sends out the temporary worker."""
    ref = work["work_ref"]
    state = read(conn, ref)
    if "stop" in spec:
        return end(core, conn, ref, at)
    if switches(spec):
        if "paused" in spec and (spec["paused"] is not state["paused"] or "until" in state or "until" in spec):
            if "until" in spec or not spec["paused"]:
                require_executor(core, conn, work, state)
            state.pop("until", None)
            if "until" in spec:
                state["until"] = _moment(spec["until"], state["settings"]["timezone"], at)
            state["paused"] = spec["paused"]
            advance(conn, ref, state, at)
        elif "skip_round" in spec:
            state.pop("seen", None)
            settle(core, conn, ref, state)
        save(conn, ref, state)
        return state
    wanted, old = settings(spec, state, assignee), state["settings"] if state else {}
    unit, project = wanted["recipient"], work["project_ref"]
    # Forms round-trip the saved recipient, a former manager included: that falls back to the manager of today.
    if unit and unit != old.get("recipient") and not core._can_manage_project(conn, unit, project):
        managers = ", ".join(sorted(core._project_managers(conn, project)))
        raise ResultRefused("forbidden", f"汇报收件人须有该项目管理权：{managers}",
                            en=f"Reports must go to a project manager: {managers}")
    if unit or work["created_by"] == actor:
        wanted["recipient"] = _manager(core, conn, work, unit or actor) or ""
    state = {**(state or {"paused": False, "reported": work["epoch"] - 1}), "settings": wanted, "owner": owner or actor}
    require_executor(core, conn, work, state)
    moved = old.get("timezone") != wanted["timezone"]
    if old.get("interval") != wanted.get("interval") or old.get("at") != wanted.get("at") or moved and "at" in wanted:
        state.pop("next_at", None)
        advance(conn, ref, state, at)
    if "report_at" not in wanted:
        due.clear(conn, DIGEST, ref, now_ts=at)
    elif old.get("report_at") != wanted["report_at"] or moved:
        due.arm(conn, DIGEST, ref, _next(wanted, at, "report_at"), now_ts=at)
    save(conn, ref, state)
    if old and old["recipient"] != wanted["recipient"]:
        reroute(core, conn, at, work_ref=ref)
        state = read(conn, ref)
    return state


def done_by(conn, ref, owner, worker, at):
    """Who does the round now does the ones after it too: a person, or a temporary worker that `owner` sent."""
    state = read(conn, ref)
    if state:
        state["settings"].pop("worker", None)
        state["settings"].update(temporary=worker is not None, **({"worker": " ".join(worker)} if worker else {}))
        state["owner"] = owner
        spent(conn, ref, state, at)
        save(conn, ref, state)


def end(core, conn, ref, at):
    """It no longer repeats."""
    state = read(conn, ref)
    if state:
        settle(core, conn, ref, state)
        conn.execute("DELETE FROM meta WHERE k=?", (PREFIX + ref,))
        due.clear(conn, ROUND, ref, now_ts=at)
        due.clear(conn, DIGEST, ref, now_ts=at)
        core._archive_work_notices(conn, ref, REPORT, unaccepted_only=True)


# --------------------------------------------------------------------------- the clock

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


def _resume(state, at):
    """The day it was paused until has come."""
    if state.get("until", at + 1) <= at:
        del state["until"]
        state["paused"] = False


def advance(conn, ref, state, at):
    """On to the first time after now, or from the day it is paused until. Times that went by are not made up for."""
    _resume(state, at)
    spec, last = state["settings"], state.get("next_at")
    if state["paused"] and "until" not in state:
        due.clear(conn, ROUND, ref, now_ts=at)
        return
    after = state["until"] - 1 if state["paused"] else at
    if "at" in spec or last is None:
        state["next_at"] = _next(spec, after, "at")
    else:                       # A pause moves no time of day: an interval keeps counting from where it was.
        state["next_at"] = last + (int((after - last) // spec["interval"]) + 1) * spec["interval"]
    due.arm(conn, ROUND, ref, state["next_at"], now_ts=at)


def spent(conn, ref, state, at):
    """This time has had its round: on to the next. A paused one was started by hand and stays paused."""
    if state["paused"] or state["next_at"] <= at:
        advance(conn, ref, state, at)


def run_now(core, conn, work, state, at):
    """Send the temporary worker out for the next round at once, by the same road as when its time comes."""
    ref = work["work_ref"]
    require_executor(core, conn, work, state)
    if under_way(conn, ref):
        raise ResultRefused("conflict", "临时工正在执行这件 Work", en="A temporary worker is running this Work",
                            work_ref=ref, reason_code="assistant_running")
    if on_hold(conn, work):
        raise ResultRefused("conflict", "%s 还在等，先用 action=continue 不再等" % ref,
                            en="%s is still waiting; end that with action=continue first" % ref, work_ref=ref, reason_code="waiting")
    send(conn, ref, state, at)


def send(conn, ref, state, at):
    """The worker goes out for the round that is down at once."""
    state["next_at"] = at
    due.arm(conn, ROUND, ref, at, now_ts=at)
    save(conn, ref, state)


def still_due(conn, ref, at):
    """Whether the round to be launched is still wanted now: it may have been paused or put off a moment ago."""
    row = due.get(conn, due.due_key(ROUND, ref))
    return bool(row) and row["state"] == "armed" and row["due_at"] <= at + LAUNCH_RETRY


def _when(state):
    return datetime.fromtimestamp(state["next_at"], ZoneInfo(state["settings"]["timezone"]))


def view(state, *, brief=False):
    """What a reader sees: when the next round starts and what stands in the way."""
    trouble = state.get("trouble")
    return {**({} if brief else {"settings": state["settings"]}),
            **({"paused": True} if state["paused"] else {}),
            **({"next_at": _when(state).isoformat(timespec="seconds")} if not state["paused"] or "until" in state else {}),
            **({"trouble": {key: trouble[key] for key in ("kind", "round", "reason", "report", "sub_ref") if trouble.get(key)}}
               if trouble else {})}


def mark(conn, items):
    """Say of the Works in a list which ones repeat, and when next."""
    by_ref = {row["k"][len(PREFIX):]: json.loads(row["v"]) for row in conn.execute(
        "SELECT k,v FROM meta WHERE k IN (SELECT value FROM json_each(?))",
        (json.dumps([PREFIX + item["work_ref"] for item in items]),))} if items else {}
    for item in items:
        if state := by_ref.get(item["work_ref"]):
            item["recurrence"] = view(state, brief=True)
            if state["settings"]["temporary"]:
                item["temporary_worker"] = True


def under_way(conn, ref):
    """Whether a temporary worker is at it right now."""
    return conn.execute("SELECT 1 FROM meta WHERE k=? AND json_extract(v,'$.status')='running'", ("work.once:" + ref,)).fetchone()


def on_hold(conn, work):
    from work_runnable import _open_dependencies
    return bool(work["waiting_json"]) or bool(_open_dependencies(conn, [work["work_ref"]]))


class Deadline(Handler):
    """Opens the round whose time has come, or says that the one before it is still out."""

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
        if not state or not work:
            due.clear(conn, kind, ref, now_ts=at)
            return {"decision": "inactive"}
        archived = conn.execute("SELECT 1 FROM meta WHERE k=?", (PROJECT_ARCHIVE_PREFIX + work["project_ref"],)).fetchone()
        if kind == DIGEST:
            if not archived:
                report(self.core, conn, work, state, at)
            due.arm(conn, kind, ref, _next(state["settings"], at, "report_at"), now_ts=at)
            save(conn, ref, state)
            return {"decision": "digest"}
        _resume(state, at)
        held, opened = archived or on_hold(conn, work), False
        if work["state"] == "Planned" and not held and not under_way(conn, ref):
            if state["settings"]["temporary"]:
                # The launch moves the clock on. Should Office stop before it, this comes round again.
                due.arm(conn, kind, ref, at + LAUNCH_RETRY, now_ts=at)
                return {"decision": "launch", "action": {"kind": "work_round_start", "work_ref": ref}}
            self._open(conn, work, at)
            opened = True
        elif work["state"] == "Active" and not held:
            # Only a round that was already under way the last time is late.
            if state.get("seen") == work["epoch"] and (state.get("trouble") or {}).get("kind") != OVERDUE:
                trouble(self.core, conn, work, state, OVERDUE, at)
            state["seen"] = work["epoch"]
        else:
            state.pop("seen", None)
        spent(conn, ref, state, at)
        if opened:
            # Opened long after its time, as when the Mac slept, it is not late yet when the next one comes right behind.
            left, span = state["next_at"] - at, state["settings"].get("interval", state["next_at"] - current["due_at"])
            state["seen"] = work["epoch"] if 2 * left >= span else None
        save(conn, ref, state)
        return {"decision": "round"}

    def _open(self, conn, work, at):
        from work_flow import _bump
        ref, core = work["work_ref"], self.core
        conn.execute("DELETE FROM meta WHERE k=?", ("work.once:" + ref,))       # Of the worker that did an earlier round.
        version = _bump(conn, work, "work.start", {"round": work["epoch"], "scheduled": True}, core.SYSTEM_MAIL_SENDER,
                        core._now(at), f"scheduled:{ref}:{work['epoch']}:{int(at)}", {"state": "Active"})
        core._notify_work(conn, {"work_ref": ref, "version": version}, "assigned", None, at, template="work_due", more={"round": work["epoch"]})


# --------------------------------------------------------------------------- rounds that count, and those that do not

def delivered(core, conn, work, sub_ref, at, *, counts):
    """A round came in. All well, nobody is woken: only a problem it found, or a digest that is now due, goes out.
    Returns that letter and its kind."""
    ref = work["work_ref"]
    state = read(conn, ref)
    if not state:
        return None
    found = conn.execute("SELECT json_extract(payload_json,'$.issue') FROM work_events WHERE work_ref=? AND op='work.publish'"
                         " AND json_extract(payload_json,'$.sub_ref')=?", (ref, sub_ref)).fetchone()
    sub = conn.execute("SELECT note, epoch_at_submit FROM subs WHERE sub_ref=?", (sub_ref,)).fetchone()
    sent = None
    if not (found and found[0]):
        if counts or (state.get("trouble") or {}).get("kind") != FOUND:     # Late or failed is over once it is handed in.
            settle(core, conn, ref, state)
    elif (state.get("trouble") or {}).get("sub_ref") != sub_ref:
        sent = trouble(core, conn, work, state, FOUND, at, number=sub["epoch_at_submit"], report=sub["note"], sub_ref=sub_ref), ISSUE
    if counts and state["settings"].get("report_every"):
        digest = report(core, conn, work, state, at, least=state["settings"]["report_every"])
        sent = sent or digest and (digest, REPORT)
    save(conn, ref, state)
    return sent


def failed(core, conn, ref, reason, at, *, report=None):
    """A temporary worker came back with nothing. The round stays open and is tried again the next time."""
    state = read(conn, ref)
    if not state:
        return
    from work_flow import _bump
    work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
    reason = str(reason)[:1200]
    _bump(conn, work, "work.cycle_failed", {"round": work["epoch"], "reason": reason, "report": (report or "")[:600]},
          core.SYSTEM_MAIL_SENDER, core._now(at), f"round-failed:{work['epoch']}:{int(at)}", {})
    spent(conn, ref, state, at)
    trouble(core, conn, work, state, FAILED, at, reason=reason, report=report)
    save(conn, ref, state)


def report(core, conn, work, state, at, *, least=1):
    """The rounds since the last digest in one letter, once there are this many of them."""
    rows = conn.execute(
        "SELECT sub_ref, substr(note,1,440) AS note, change_set_json, epoch_at_submit AS number, count(*) OVER () AS total FROM subs"
        " WHERE work_ref=? AND final=1 AND state IN ('accepted','effective') AND epoch_at_submit>? AND epoch_at_submit<?"
        " ORDER BY epoch_at_submit DESC LIMIT 5", (work["work_ref"], state["reported"], work["epoch"])).fetchall()
    unit = rows and rows[0]["total"] >= least and _manager(core, conn, work, state["settings"]["recipient"])
    if not unit:
        return None
    results = "\n".join(line for row in reversed(rows) for line in
                        (f"{row['sub_ref']} · {row['note']}", *_evidence(row["sub_ref"], row["change_set_json"])))
    sent = _letter(core, conn, "work_digest", unit, REPORT, f"{state['reported']}-{rows[0]['number']}", work, at,
                   {"count": rows[0]["total"], "results": results})
    state["reported"] = rows[0]["number"]
    return sent


# --------------------------------------------------------------------------- what stands in the way

def _route(core, conn, work, requested):
    """{address: whether it manages the project}, whoever the reports go to first."""
    from delivery.coord import supervisors
    owner = conn.execute("SELECT owner_ref FROM projects WHERE project_ref=?", (work["project_ref"],)).fetchone()
    return supervisors(core, conn, work["project_ref"], first=(requested, owner and owner[0]), operator=core._request_user())


def _manager(core, conn, work, requested):
    return next((name for name, managed in _route(core, conn, work, requested).items() if managed), None)


def _evidence(sub_ref, change_set_json):
    files = [change["ref"] for change in json.loads(change_set_json) if change.get("op") != "delete"]
    lines = ["office_work_read(" + json.dumps({"sub_ref": sub_ref, "path": ref}, ensure_ascii=False) + ")" for ref in files[:4]]
    if len(files) > 4:
        lines.append("office_work_get(" + json.dumps({"work_ref": sub_ref.rsplit("/", 1)[0], "material": "*", "source": sub_ref}) + ")")
    return lines


def _letter(core, conn, text, unit, kind, occurrence, work, at, fields, sub_ref=None):
    ref = work["work_ref"]
    fact = f"{kind}:{ref}:{occurrence}"
    letter_id = "round-" + hashlib.sha256(fact.encode()).hexdigest()[:24]
    core.notice_letter(text, [unit], {"work_ref": ref, "project_ref": work["project_ref"], "assignee": work["assignee_ref"], **fields},
                       letter_id=letter_id, kind=kind, fact_key=fact, work_ref=ref, sub_ref=sub_ref, conn=conn, now_ts=at)
    return {"letter_id": letter_id, "boxes": [unit]}


def supervision_notice(fact):
    """Whether this went to someone standing in for a manager: it names the project and nothing of the Work."""
    return isinstance(fact, str) and fact.startswith(f"{ISSUE}:") and ":supervision:" in fact


def trouble(core, conn, work, state, kind, at, *, number=None, reason="", report=None, sub_ref=None):
    """One open trouble per Work, told once. The same one again is no news; another takes its place."""
    old, text = state.get("trouble"), (report or "").strip()[:600]
    new = {"kind": kind, "round": number or work["epoch"], "reason": reason, "report": text, "sub_ref": sub_ref}
    same = old and old["kind"] == kind and (old["reason"] == reason if kind == FAILED else old["report"] == text)
    if same:
        state["trouble"] = {**old, **new}
    else:
        if old and old.get("letter") and (kind == FOUND or old["kind"] != FOUND):    # What a round found outlives a failure after it.
            _archive(conn, old["letter"])
        state["trouble"] = new
    return _tell(core, conn, work, state, at)


def _tell(core, conn, work, state, at, *, handover=None):
    """Put the open trouble to whoever handles it now: the one who has it keeps it while it is still theirs."""
    now, route = state["trouble"], _route(core, conn, work, state["settings"]["recipient"])
    first, held = next(iter(route), None), now.get("box")
    unit = first if held == first else core._next_in_command(conn, route)
    if not unit:
        return None
    if now.get("letter"):
        taken_in = handover == unit and conn.execute("SELECT 1 FROM letter_states WHERE letter_id=? AND box=? AND accepted_at IS NOT NULL",
                                                     (now["letter"], unit)).fetchone()
        if unit == held and now["managed"] is route[unit] and not taken_in:
            return {"letter_id": now["letter"], "boxes": [unit]}
        _archive(conn, now["letter"])
    now.update(box=unit, managed=route[unit], sent=now.get("sent", 0) + 1)
    evidence = conn.execute("SELECT change_set_json FROM subs WHERE sub_ref=?", (now["sub_ref"],)).fetchone()
    said = "\n".join(filter(None, (now["report"], *(_evidence(now["sub_ref"], evidence[0]) if evidence else ()))))
    sent = _letter(core, conn, "work_round_" + now["kind"] if route[unit] else "work_round_unmanaged", unit, ISSUE,
                   f"{'' if route[unit] else 'supervision:'}{now['round']}:{now['kind']}:{int(at)}:{now['sent']}", work, at,
                   {"round": now["round"], "reason": now["reason"], "report": said and "\n" + said,
                    "next": "-" if state["paused"] and "until" not in state else _when(state).strftime("%m-%d %H:%M")},
                   sub_ref=now["sub_ref"] if route[unit] else None)
    now["letter"] = sent["letter_id"]
    return sent


def _archive(conn, letter_id):
    conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                 " WHERE letter_id=? AND state_reason IS NOT 'obsolete'", (letter_id,))


def settle(core, conn, ref, state):
    """What stood in the way is over."""
    if state.pop("trouble", None):
        core._archive_work_notices(conn, ref, ISSUE)


def reroute(core, conn, at, *, project=None, work_ref=None, handover=None):
    """The people changed: open trouble in this project and those under it goes to whoever handles it now."""
    projects = json.dumps(sorted(core._projects_under(conn, (project,)))) if project else None
    for row in conn.execute(
            "SELECT w.*, m.v FROM meta m JOIN work w ON w.work_ref=substr(m.k,?) WHERE m.k GLOB ?"
            " AND json_type(m.v,'$.trouble')='object' AND (? IS NULL OR w.project_ref IN (SELECT value FROM json_each(?)))"
            " AND (? IS NULL OR w.work_ref=?)",
            (len(PREFIX) + 1, PREFIX + "*", projects, projects, work_ref, work_ref)).fetchall():
        state = json.loads(row["v"])
        _tell(core, conn, row, state, at, handover=handover)
        save(conn, row["work_ref"], state)


# --------------------------------------------------------------------------- what earlier releases left

def upgrade(core, conn, at):
    """Work on a schedule used to be a kind of its own, whose runs were drafts on one endless round.
    What it did so far stays as it is and counts as the first round; from here on each time is a round."""
    from work_flow import _bump
    for key, value in conn.execute("SELECT k,v FROM meta WHERE k GLOB 'work.periodic:*'").fetchall():
        ref, old = key.partition(":")[2], json.loads(value)
        work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
        clock = conn.execute("SELECT due_at FROM due WHERE due_key=? AND state='armed'", ("work_periodic:" + ref,)).fetchone()
        conn.execute("DELETE FROM meta WHERE k=?", (key,))
        conn.execute("DELETE FROM due WHERE due_key IN (?,?)", ("work_periodic:" + ref, "work_digest:" + ref))
        core._archive_work_notices(conn, ref, "work.cycle", "work.assigned")
        run = old.get("active") or {}
        _archive(conn, run.get("overdue"))
        if not work or work["state"] not in ("Planned", "Active"):      # A final delivery was how it ended.
            continue
        result = conn.execute("SELECT sub_ref FROM subs WHERE work_ref=? AND state='effective' ORDER BY seq DESC LIMIT 1", (ref,)).fetchone()
        number, now = work["epoch"] + bool(result), core._now(at)
        if result:
            conn.execute("UPDATE subs SET final=1 WHERE sub_ref=?", result)
        _bump(conn, work, "work.again" if result else "work.schedule", {"round": number, "ask": None, "scheduled": True},
              core.SYSTEM_MAIL_SENDER, now, "upgrade:" + ref, {"epoch": number, "state": "Planned"})
        work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
        state = {"settings": old["settings"], "paused": old["paused"], "owner": old["owner"],
                 "reported": number - 1 - bool(result and old.get("unreported"))}
        if run and run["temporary"]:        # Its worker stopped with the earlier release.
            conn.execute("UPDATE meta SET v=json_set(v,'$.scheduled',json('true')) WHERE k=? AND json_extract(v,'$.status')='running'",
                         ("work.once:" + ref,))
        elif run:                           # Someone is at it: they hear how it is handed in now.
            Deadline(core)._open(conn, work, at)
            state["seen"] = number
        if clock and not state["paused"]:
            state["next_at"] = clock[0]     # One that has just come is still to be kept.
            due.arm(conn, ROUND, ref, clock[0], now_ts=at)
        else:
            advance(conn, ref, state, at)
        if "report_at" in state["settings"]:
            due.arm(conn, DIGEST, ref, _next(state["settings"], at, "report_at"), now_ts=at)
        if old.get("last_issue"):
            _carry(core, conn, work, state, old, at)
        save(conn, ref, state)


def _carry(core, conn, work, state, old, at):
    """A problem nobody has settled stays open, with the letter that told of it."""
    sub, reason, report = old.get("issue_sub_ref"), old["last_issue"], old.get("issue_report") or ""
    state["trouble"] = {"kind": FOUND if sub else FAILED, "round": max(work["epoch"] - 1, 1), "sub_ref": sub,
                        "reason": "" if sub else reason, "report": (report or reason) if sub else report}
    letter = conn.execute("SELECT l.letter_id,s.box,l.meta_json FROM letters l JOIN letter_states s USING(letter_id)"
                          " WHERE l.letter_id=? AND s.state_reason IS NOT 'obsolete'", (old.get("issue_notice"),)).fetchone()
    if letter:
        state["trouble"].update(letter=letter["letter_id"], box=letter["box"], sent=1,
                                managed=not supervision_notice(json.loads(letter["meta_json"]).get("fact_key")))
    else:
        _tell(core, conn, work, state, at)
