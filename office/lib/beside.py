"""What comes along beside an answer: what a position learned, the project's documents, the Work somebody still holds,
shared tools, a word about keeping a rule.

Each of them only says what it has, item by item, and when it fits. Whether this session is told an item now is decided in
one place, `_tell`, by one rule: what is still in its context and has not changed is not told again. So it hears of an item
it was never told, one that has changed, and all of them again once its context was compacted.
"""
import time
import traceback

import position_knowledge
import work_business
import work_flow
import work_result
import work_runnable
from lib import project_documents, shared_tools, work_once, work_schedule, work_usage
from lib.log import log
from lib.mail import letter_meta

HOUR, DAY = 3600, 86400
#: The answers that let someone start on a job. What their position learned for it comes along.
KNOWLEDGE_OPS = frozenset({"work.create", "work.update", "work.get", "work.list", "letter.read"})
#: And the project's documents. A list of Work opens no job.
DOCUMENT_OPS = KNOWLEDGE_OPS - {"work.list"}
#: Where a session that was already open hears of a shared tool registered since: the opening context, or its next job.
SHARED_TOOL_OPS = KNOWLEDGE_OPS | {"office.context"}
#: One step ends here and the session may stop, so the answer names the Work it still holds. Recording or changing
#: Work and saving a draft happen in the middle of a job: naming it then would only talk over what is being done.
STEP_ENDS = frozenset({"letter.send", "request.create", "coord.respond", "work.review"})
#: With these something may now be in somebody else's hands.
HANDS_OVER = frozenset({"work.publish", "work.create", "work.update", "letter.send", "request.create"})
#: With one of these somebody is looking something up, not starting on it.
LOOKUPS = ("cursor", "summary", "history", "material", "source", "reviewable")
WORK_SHOWN = 8


def _with_the_job(result, beside):
    """A letter that hands over Work brings the Work along, so what belongs to the job goes in there."""
    letter = result.get("letter") or {}
    if beside and letter.get("work"):
        return {**result, "letter": {**letter, "work": {**letter["work"], **beside}}}
    return {**result, **beside}


class BesideOperations:
    def _with_beside(self, binding, actor, op, payload, result):
        delivers = op == "work.publish" and payload.get("final") or op == "work.create" and payload.get("result")
        ends_step = delivers or op in STEP_ENDS
        moments = ((op in ("letter.read", "knowledge.read") or op == "office.context" and payload.get("shown"), self._has_read),
                   (op in KNOWLEDGE_OPS, self._with_knowledge),
                   (op in DOCUMENT_OPS, self._with_documents),
                   (ends_step, self._open_work),
                   (op == "work.create" and not ends_step, self._work_so_far),
                   (delivers, self._with_knowledge_note),
                   (op == "knowledge.read" or op == "work.create" and not ends_step, self._with_sub_projects),
                   (op in SHARED_TOOL_OPS and not payload.get("summary"), self._with_shared_tools),
                   (op in HANDS_OVER, self._answer_to_come))
        sources = [add for now, add in moments if now]
        if not sources or actor == self._request_user():
            return result
        for add in sources:
            try:
                result = add(binding, actor, op, payload, result)
            except Exception:                   # noqa: BLE001  The operation itself has already committed.
                log(traceback.format_exc())
        return result

    # ------------------------------------------------------------ what this session was told
    def _told_of(self, conn, binding, kind):
        """{key: [version, when]} of what this session was told of one kind; None before the first time.
        `when` is None for what stays for good, and a third item marks what it knew without being told."""
        return self._binding_state(conn, binding, "told:" + kind).get("told")

    def _save_told(self, conn, binding, kind, told, now):
        self._save_binding_state(conn, binding, "told:" + kind, {"told": told}, now)

    def _holds_since(self, conn, binding, now):
        """What this session was told after this moment is still in its context.

        It goes when the context is compacted, and the session's tool reports that. One that joined by command never does,
        Codex and Antigravity do so only when the turn ends, and a window not reopened since an update may not know how:
        for those, nothing counts as still there after an hour. For the others it is a day: a report can get lost while
        Office restarts, and a conversation can be taken back to an earlier point."""
        late = (binding[0].startswith(("codex-", "agy-")) or self._checks_own_mail(conn, binding[0])
                or work_usage.needs_reopening(self.loaded_version(conn, binding[0])["version"]))
        return max(self._binding_state(conn, binding, "compacted").get("at", 0), now - (HOUR if late else DAY))

    def starts_afresh(self, binding_id):
        """Joined by command once more under the name it had: a new conversation goes on as this member, and holds nothing
        of what the last one was told."""
        now = time.time()
        with self._txn() as conn:
            row = conn.execute("SELECT generation FROM bindings WHERE binding_id=? AND state='active'", (binding_id,)).fetchone()
            if row:
                self._save_binding_state(conn, (binding_id, row["generation"]), "compacted", {"at": now}, now)

    def _tell(self, binding, kind, items, among=None, *, again=None, limit=None):
        """(which of `items` to say now, which it still holds that are gone). Both are written down as said.

        `items` is all there is of this kind, {key: version}, and `among` the ones that fit this moment. With `again` they
        ask for something to be done: said again after that many seconds and not sooner, whatever became of the context."""
        now = time.time()

        def judge(conn):
            told = self._told_of(conn, binding, kind) or {}
            since = now - again if again else self._holds_since(conn, binding, now)
            held = {key: entry[0] for key, entry in told.items() if entry[1] is None or entry[1] > since}
            due = [key for key in (items if among is None else among) if key not in held or held[key] != items[key]]
            return told, due[:limit], [key for key in held if key not in items]

        with self._txn(read_only=True) as conn:
            _, due, gone = judge(conn)
        if due or gone:
            with self._txn() as conn:
                told, due, gone = judge(conn)
                self._save_told(conn, binding, kind, {**{key: told[key] for key in told if key in items},
                                                      **{key: [items[key], now] for key in due}}, now)
        return due, gone

    def _knows(self, conn, binding, kind, items, *, stays=False):
        """This session has these already: it wrote or changed them itself, or (`stays`) has them in its prompt for good.
        A version of None: it took the item away."""
        if not binding[0]:
            return
        now, told = time.time(), dict(self._told_of(conn, binding, kind) or {})
        for key, version in items.items():
            before = told.pop(key, None)
            if version is not None:
                told[key] = [version, None if stays or before and before[:2] == [version, None] else now, True]
        self._save_told(conn, binding, kind, told, now)

    # ------------------------------------------------------------ what a position learned
    def _has_read(self, binding, actor, op, payload, result):
        """The general entries stand in who it is and in the letter that welcomes it to a position, and all of them in what
        its position learned. Having read them there, it need not get them with its first job as well."""
        letter = result.get("letter") or {}
        if op == "letter.read" and letter.get("system_kind") != "position.welcome":
            return result
        now = time.time()
        with self._txn() as conn:
            read = ({seat["role"]: seat["knowledge"]["general"] for seat in result["positions"]} if op == "office.context" else
                    {held: result["entries"] for held in self._positions_of(conn, actor) if held == result["position"]}
                    if op == "knowledge.read" else
                    {position: [entry for entry in position_knowledge.general(conn, position)[0]
                                if position_knowledge.line(entry) in letter["body"]] for position in self._positions_of(conn, actor)})
            for position, entries in read.items():
                if entries:
                    kind = "knowledge:" + position
                    self._save_told(conn, binding, kind, {**(self._told_of(conn, binding, kind) or {}),
                                                          **{entry["id"]: [entry["version"], now] for entry in entries}}, now)
        return result

    def _with_knowledge(self, binding, actor, op, payload, result):
        """What the position learned for the job this answer lets its reader start on."""
        with self._txn(read_only=True) as conn:
            moment = self._knowledge_moment(conn, actor, op, payload, result)
            if not moment:
                return result
            position, uses, project = moment
            versions, fitting = position_knowledge.at(conn, position, uses, project and [project, *self._projects_above(conn, project)] or ())
        due, gone = self._tell(binding, "knowledge:" + position, versions,
                               [entry["id"] for entries, _left_out in fitting.values() for entry in entries])
        return _with_the_job(result, position_knowledge.beside(position, fitting, due, gone))

    def _knowledge_moment(self, conn, actor, op, payload, result):
        """(position, uses, project) of the job this answer opens, or None when it opens none.

        Handing out, doing and reviewing Work each have entries of their own; the general ones go with all three."""
        mine = work_result.principals(conn, actor)

        def manages(project):
            """The seat this person manages it from: its own, or that of the nearest project above."""
            for ref in (project, *self._projects_above(conn, project)):
                if seats := self._project_managers(conn, ref).keys() & mine:
                    return next(iter(seats)) if len(seats) == 1 else None

        if any(payload.get(key) for key in LOOKUPS):
            return None
        if op == "work.list":
            project = payload.get("project_ref")
            position = manages(project) if project and payload.get("role") == "managed" else None
            return position and (position, ("general", "plan"), project)
        ref = result.get("work_ref")
        if op == "letter.read":
            letter = result.get("letter") if payload.get("accept_on_read") and result["box"] in mine else None
            if not letter:
                return None
            if not letter["system"]:
                # A helper often gets its jobs by letter, with no Work. What a manager is asked by letter is mostly questions.
                position = work_flow.knowledge_position(conn, result["box"])
                if not position or letter.get("letter_class") != "request" or letter["terminal"]:
                    return None
                seat = conn.execute("SELECT project_ref, manager FROM position_holders WHERE position=?", (position,)).fetchone()
                return None if seat["manager"] else (position, ("general", "execute"), seat["project_ref"])
            ref = letter_meta(conn.execute("SELECT meta_json FROM letters WHERE letter_id=?",
                                           (letter["letter_id"],)).fetchone()[0]).get("work_ref")
        elif op == "work.update" and payload["action"] not in ("start", "assign"):
            return None
        work = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone()
        opened = op in ("work.get", "letter.read")
        if work is None or opened and work["waiting_json"]:
            return None
        state, manager = work["state"], manages(work["project_ref"])
        if opened and state == work_flow.WORK_SUBMITTED and work["reviewer_ref"] in mine:
            whose, uses = work["reviewer_ref"], ("review",)
        elif ((state == work_flow.WORK_ACTIVE or op == "work.create" and payload.get("result")) and work["assignee_ref"] in mine
                and work_once.read(conn, work_once.RUN_PREFIX + ref) is None):
            # How to split a big Work is decided when its manager starts on it.
            whose, uses = work["assignee_ref"], ("plan", "execute") if work_business.big_of(conn, ref) == ref else ("execute",)
        elif manager and state == (work_runnable.WORK_PLANNED if opened else work_flow.WORK_ACTIVE):
            whose, uses = manager, ("plan",)
        else:
            return None
        position = work_flow.knowledge_position(conn, whose)
        return position and (position, ("general", *uses), work["project_ref"])

    def _with_knowledge_note(self, binding, actor, op, payload, result):
        """A word at a natural end that what was learned can be kept. Nothing waits for it, and it comes twice a day at most."""
        ref = result["work_ref"]
        with self._txn(read_only=True) as conn:
            position = work_flow.knowledge_position(conn, work_flow._work_row(conn, ref)["assignee_ref"])
            if position is None:
                return result
            big = work_flow._work_row(conn, work_business.big_of(conn, ref))
            owns_big = work_flow.knowledge_position(conn, big["assignee_ref"]) == position
            corrected = (conn.execute("SELECT 1 FROM reviews WHERE work_ref=? AND decision='return'", (ref,)).fetchone() is not None
                         or owns_big and work_business.added_after_delivery(conn, ref, big["work_ref"]))
            steps = [row[0] for row in conn.execute(
                "SELECT w.state FROM work_relations r JOIN work w ON w.work_ref=r.work_ref WHERE r.target_work_ref=?"
                " AND r.relation='belongs_to' AND r.removed_at IS NULL", (big["work_ref"],))]
            closes_big = (owns_big and len(steps) > 1
                          and not {work_runnable.WORK_PLANNED, work_flow.WORK_ACTIVE}.intersection([big["state"], *steps]))
            kind = "knowledge_note:" + position
            noted = max((entry[1] for entry in (self._told_of(conn, binding, kind) or {}).values()), default=0)
            if not position_knowledge.worth_noting(conn, position, eventful=corrected or closes_big, noted=noted, now=time.time()):
                return result
        # A rule set by a correction is told apart, so that an ordinary word earlier in the day does not use it up.
        words = {"corrected": 0, "other": 0}
        if not self._tell(binding, kind, words, ["corrected" if corrected else "other"], again=DAY)[0]:
            return result
        if corrected:
            with self._txn() as conn:
                self._knows(conn, binding, kind, {"other": 0})
        return {**result, "knowledge_note": position_knowledge.note(position, self._locale_of(self._config(), actor))}

    # ------------------------------------------------------------ the project's documents
    def _with_documents(self, binding, actor, op, payload, result):
        if any(payload.get(key) for key in (*LOOKUPS, "planned")) or op == "work.update" and payload["action"] != "start":
            return result
        ref = ((result.get("letter") or {}).get("work") or result).get("work_ref")
        with self._txn(read_only=True) as conn:
            work = ref and conn.execute("SELECT project_ref, state FROM work WHERE work_ref=?", (ref,)).fetchone()
            if not work or work["state"] not in ("Planned", "Active", "Submitted") and op != "work.create":
                return result
            levels = self._documents_by_level(conn, actor, work["project_ref"])
        told, taken_off = [], []
        for project, documents, counting in levels:
            due, gone = self._tell(binding, "documents:" + project, project_documents.versions(documents), [doc["name"] for doc in counting])
            told += [doc for doc in counting if doc["name"] in due]
            taken_off += gone
        here = {doc["name"] for _project, documents, _counting in levels for doc in documents}
        return _with_the_job(result, project_documents.beside(
            told, [name for name in taken_off if name not in here], self._locale_of(self._config(), actor)))

    # ------------------------------------------------------------ the projects under the ones this person manages
    def _with_sub_projects(self, binding, actor, op, payload, result):
        """A manager hears which sub-projects there are where the work is cut up: with the position's rules, and with a new big Work."""
        if op == "work.create" and payload.get("parent_work_ref"):
            return result
        with self._txn(read_only=True) as conn:
            under = {ref: self._sub_projects(conn, actor, ref) for ref in sorted(self._projects_run_by(conn, actor))}
        below = {row["project_ref"]: row for rows in under.values() for row in rows}
        here = [row["project_ref"] for row in under.get(result["project_ref"], ())] if op == "work.create" else None
        due, _gone = self._tell(binding, "sub_projects", {ref: [row["name"], *row["managers"]] for ref, row in below.items()}, here)
        if not due:
            return result
        return {**result, "sub_projects": [below[ref] for ref in below if ref in due],
                "sub_projects_note": self.notice_text(actor, "sub_projects")["note"]}

    # ------------------------------------------------------------ shared tools
    def _with_shared_tools(self, binding, actor, op, payload, result):
        """The opening context names every shared tool. Later answers name the ones not yet told."""
        opening = op == "office.context"
        with self._txn(read_only=True) as conn:
            tools = {tool["name"]: tool for tool in shared_tools.visible(conn, actor)}
            maintains = shared_tools.maintained_by(conn, actor) if opening else []
            first = self._told_of(conn, binding, "shared_tools") is None
        names = dict.fromkeys(tools, 0)
        if opening:
            # A host asks before every run, and keeps in its prompt what it was told first. What a model asked for itself
            # (`shown`) goes with its context.
            if first or payload.get("shown"):
                with self._txn() as conn:
                    self._knows(conn, binding, "shared_tools", names, stays=not payload.get("shown"))
            return {**result, **({"shared_tools": list(tools)} if tools else {}), **({"maintains_shared_tools": maintains} if maintains else {})}
        fresh, _gone = self._tell(binding, "shared_tools", names, limit=8)
        if not fresh:
            return result
        locale = "zh" if self._locale_of(self._config(), actor) == "zh" else "en"
        listed = shared_tools.TEXT["skill"]["and"][locale].join(
            f"{name} ({shared_tools.short(tools[name]['description'])})" for name in fresh)
        return {**result, "new_shared_tools": shared_tools.TEXT["session"]["new"][locale].format(tools=listed)}

    # ------------------------------------------------------------ Work still in somebody's hands
    def _held_work(self, conn, actor):
        """{ref: row} of the open Work of this person that they do themselves, newest first. What the clock will open is not theirs to start."""
        mine = sorted(work_result.principals(conn, actor))
        return {row["work_ref"]: row for row in conn.execute(
            "SELECT work_ref, state, waiting_json, substr(objective, 1, 80) AS objective FROM work"
            f" WHERE state IN ('Planned','Active') AND assignee_ref IN ({','.join('?' * len(mine))})"
            " AND NOT EXISTS(SELECT 1 FROM meta WHERE k=?||work_ref OR state='Planned' AND k=?||work_ref) ORDER BY rowid DESC",
            (*mine, work_once.RUN_PREFIX, work_schedule.PREFIX))}

    def _answer_to_come(self, binding, actor, op, payload, result):
        """What was handed over is somebody else's now, and this session is woken when they are done. Said right then:
        one that is not sure of it holds its turn open, asking again and again, or does the other's part itself."""
        state, ref = result.get("state"), result.get("work_ref")
        with self._txn(read_only=True) as conn:
            if op == "request.create":
                comes = state == "pending"
            elif op == "letter.send":
                comes = payload.get("intent") == "request" and result.get("wakes")
            elif op == "work.update" and payload.get("action") not in ("assign", "again", "start", "reviewer"):
                comes = False
            else:
                work, mine = work_flow._work_row(conn, ref), work_result.principals(conn, actor)
                if result.get("status") == "running":   # A temporary worker answers the big Work it is under, else whoever sent it.
                    big = {up["assignee_ref"] for up in work_once.parent_links(conn, ref, waits=False)}
                    comes = work_schedule.read(conn, ref) is None and (not big or mine & big)
                elif state == "Submitted":    # The verdict goes to whoever did it; a temporary worker is done and never woken.
                    comes = work["assignee_ref"] in mine and work_once.read(conn, work_once.RUN_PREFIX + ref) is None
                else:                       # The result goes to whoever it is for or from. The clock reports by the clock.
                    comes = (state == "Active" and work_schedule.read(conn, ref) is None and ref not in self._held_work(conn, actor)
                             and mine & {work["assignee_ref"], work["created_by"],
                                         *(up["assignee_ref"] for up in work_once.parent_links(conn, ref, waits=True))})
            if not comes:
                return result
            by_command = self._checks_own_mail(conn, binding[0])
        return {**result, "answer_to_come": self.notice_text(actor, "answer_to_come")["by_command" if by_command else "note"]}

    @staticmethod
    def _work_shown(rows, refs):
        waits = {ref: work_business._waiting(rows[ref]) for ref in refs}
        return [{"work_ref": ref, "state": rows[ref]["state"], "objective": rows[ref]["objective"],
                 **({"waiting": waits[ref].get("on") or waits[ref].get("reason"), "since": waits[ref].get("at")}
                    if waits[ref] else {})} for ref in refs]

    def _work_so_far(self, binding, actor, op, payload, result):
        """With a manager's new Work, what else they hold, Planned included and nothing asked."""
        with self._txn(read_only=True) as conn:
            if not self._can_manage_project(conn, actor, result["project_ref"]):
                return result
            rows = self._held_work(conn, actor)
        if result["work_ref"] in rows:
            with self._txn() as conn:
                self._knows(conn, binding, "open_work", {result["work_ref"]: 0})
        shown, _done = self._tell(binding, "open_work", dict.fromkeys(rows, 0), limit=WORK_SHOWN)
        return {**result, **({"open_work": self._work_shown(rows, shown)} if shown else {})}

    def _open_work(self, binding, actor, op, payload, result):
        """At the end of a step, the Work this person still holds: they say what it waits for while still in the turn,
        instead of Office asking about the silence afterwards.

        `work_runnable` decides what can move on, as it does for the alert about a session that stopped. A wait that
        has stood for a day is named too, in case it was forgotten."""
        now = time.time()
        with self._txn(read_only=True) as conn:
            rows = self._held_work(conn, actor)
            if not rows:
                return result
            by_command = self._checks_own_mail(conn, binding[0])
        if "round" in result and result["work_ref"] in rows:       # Opened a moment ago, by this very answer.
            with self._txn() as conn:
                self._knows(conn, binding, "open_work_asked", {result["work_ref"]: 0})
        with self._txn(read_only=True) as conn:
            asked = self._told_of(conn, binding, "open_work_asked") or {}
            ready = [item["work_ref"] for item in work_runnable.runnable_work(
                         conn, actor, person=self._request_person(conn, actor), now_ts=now)["items"]
                     if item["work_ref"] in rows]
            # New Work at once. The rest together, once an hour: when one is due again the others come along, so that each
            # does not come at a time of its own, except what was named within half an hour. The longest unnamed go first:
            # a long list takes more than one answer, and its end must get its turn.
            again = HOUR / 2
            ready.sort(key=lambda ref: asked[ref][1] if ref in asked else 0)
            if not any(ref in asked and asked[ref][1] <= now - HOUR for ref in ready):
                ready = [ref for ref in ready if ref not in asked]
            day_ago = work_result.now_text(now - DAY)
            stale = [ref for ref, row in rows.items() if (wait := work_business._waiting(row)) and wait.get("at", day_ago) < day_ago]
        refs = dict.fromkeys(rows, 0)
        shown = self._tell(binding, "open_work_asked", refs, ready, again=again, limit=WORK_SHOWN)[0]
        shown += self._tell(binding, "open_work_asked", refs, stale, again=DAY, limit=WORK_SHOWN - len(shown))[0]
        if not shown:
            return result
        with self._txn() as conn:
            self._knows(conn, binding, "open_work", dict.fromkeys(shown, 0))
        text = self.notice_text(actor, "open_work")
        return {**result, "open_work": self._work_shown(rows, [ref for ref in rows if ref in shown]),
                "open_work_note": text["note"] + ("" if by_command else text["alert"])
                # Only Claude Code tells Office, as a turn ends, what it left running.
                + (text["background"] if binding[0].startswith("claude-") else "")}
