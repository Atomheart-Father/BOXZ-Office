"""Trouble with a session or its mail: who is told, whether they were, whether it still stands, and the answer to it."""
import hashlib
import json
import re
import time

import work_result
import work_runnable
from delivery import coord, due as delivery_due, selection, worker
from delivery.selection import letter_meta
from lib import host_discovery
from lib.mail import _READ_ONLY_SYSTEMS, _WORK_NOTICE_SYSTEMS
from storage import canonical_json

#: Trouble reported to whoever is next in command.
_INCIDENT_NOTICES = ("tool.due", "model.silent", "quota.exhausted", "turn.failed",
                     "turn.interrupted", "idle.work", "delivery.unconfirmed")
#: Letters that ask their reader to step in for somebody else. Unreceived, the matter itself moves on.
_SUPERVISION_NOTICES = (*_INCIDENT_NOTICES, "work.blocked", "work.cycle_issue")
#: Office's alerts about a session. What they say is the same for every reader, so the next one is given it whole.
_SESSION_ALERTS = ("tool.due", "quota.exhausted", "turn.failed", "turn.interrupted", "idle.work")


class AlertOperations:
    """Every rule about alerts. What the hosts report is recorded elsewhere; these say what comes of it."""

    # ---------------------------------------------------------------- Who is told
    MANAGER, ADMIN, USER = range(3)

    @classmethod
    def _chain_of_command(cls, conn, project_ref=None, *, first=(), about=(), trouble=None, operator=None,
                          approval=False):
        """Who may step in, nearest first, as (tier, address): the project's managers, those of each project it is
        under, the admins, the user.

        The only place that orders them. Alerts, overdue mail, blocked and recurring Work and requests all follow it.
        Admins are there to approve: they are in the line for a request (`approval`) and for nothing else, so what
        has happened to a session or its mail goes from the managers straight to the user.
        `first` names the managers who come before the others: who assigned the Work, whom a position reports to.
        Without a project they are the only managers. Whoever it is `about` is left out. Vacant positions stay in,
        because their mail waits for the next holder; `_next_in_command` passes them over.
        `trouble` is the session an alert is about. If it manages any project, only the managers of a project above that
        one and the user are over it: managers told about each other would wake each other for ever."""
        def people(ref):
            return {ref, *cls._live_holders(conn, ref)}

        active, operator = cls._active_txn_core(), cls._delivery_alert_operator(operator)
        first = [ref for ref in dict.fromkeys(first) if ref]
        ranks = [(ref, people(ref)) for ref in first]

        def rank(name):
            return next(((at, name != ref) for at, (ref, known) in enumerate(ranks) if known & people(name)),
                        (len(ranks), False))

        managers = cls._project_managers(conn, project_ref) if project_ref else first
        levels = {project_ref} if project_ref else set()
        if trouble and (runs := {ref for name, ref in cls._project_managers(conn).items() if people(trouble) & people(name)}):
            managers, levels = (), runs
        above = [name for level in sorted(levels) if not levels & set(over := cls._projects_above(conn, level))
                 for ref in over for name in sorted(cls._project_managers(conn, ref), key=rank)]
        admins = active._governance_positions() if approval and active is not None else ()
        chain = [*((cls.MANAGER, name) for name in dict.fromkeys([*sorted(managers, key=rank), *above])),
                 *((cls.ADMIN, name) for name in sorted(admins) if cls._is_position_address(conn, name)),
                 *([(cls.USER, operator)] if operator else ())]
        out = {person for ref in (*about, trouble) if ref for person in people(ref)}
        out.update(cls._archived_recipients(conn, [name for _, name in chain]))
        return [(tier, name) for tier, name in chain if not out & people(name)]

    @classmethod
    def _next_in_command(cls, conn, names, *, skip=None, operator=None):
        """The first of `names` who can be woken now. Someone passed over is not asked again at another position.

        If nobody can, the first one's mailbox keeps the letter."""
        names = list(names)
        operator, passed = cls._delivery_alert_operator(operator), set()
        for name in names:
            people = set(cls._live_holders(conn, name)) or {name}
            if name == operator or not people & passed and cls._responder_available(conn, name) and not (skip and skip(name)):
                return name
            passed |= people
        return next(iter(names), None)

    @staticmethod
    def _command_scope(conn, unit):
        """Where a position, or the positions a person holds, sit: (their project if it is one, whom they report to)."""
        rows = conn.execute("SELECT project_ref, reports_to FROM position_holders WHERE position=? OR holder=?"
                            " ORDER BY position", (unit, unit)).fetchall()
        projects = {row["project_ref"] for row in rows if row["project_ref"]}
        return (projects.pop() if len(projects) == 1 else None), [up.strip() for row in rows if (up := row["reports_to"])]

    def _monitor_work_managers(self, conn, items, actor):
        """One person per project hears of it: the manager who assigned the Work, or the next in command."""
        creators = {}
        for project, creator in conn.execute(
                "SELECT DISTINCT project_ref, created_by FROM work WHERE work_ref IN (SELECT value FROM json_each(?))"
                " ORDER BY project_ref, created_by", (json.dumps([item['work_ref'] for item in items]),)):
            creators.setdefault(project, []).append(creator)
        managers = {}
        for project, assigned_by in creators.items():
            chain = self._chain_of_command(conn, project, first=assigned_by, trouble=actor)
            name = self._next_in_command(conn, [name for _, name in chain])
            if name:
                managers.setdefault(name, []).append(project)
        return managers

    def _monitor_recipients(self, conn, actor, now_ts=None):
        """Who hears that a session is in trouble, the Work that made it theirs if there is any, and that Work."""
        items = work_runnable.runnable_work(conn, actor, person=self._request_person(conn, actor))['items']
        if items:
            projects = self._monitor_work_managers(conn, items, actor)
            routed = {project for owned in projects.values() for project in owned}
            return (list(projects), {'actor': actor, 'projects': projects} if projects else None,
                    sorted(item['work_ref'] for item in items if item['project_ref'] in routed))
        project, superiors = self._command_scope(conn, actor)
        if not project and not superiors:
            return [], None, []
        chain = self._chain_of_command(conn, project, first=superiors, trouble=actor)
        name = self._next_in_command(conn, [name for _, name in chain])
        return [name] if name else [], None, []

    @classmethod
    def _delivery_alert_operator(cls, operator=None):
        if operator is not None:
            return operator
        active = cls._active_txn_core() if hasattr(cls, "_active_txn_core") else None
        return active._request_user() if active is not None else None

    @staticmethod
    def _has_host(conn, actor):
        return conn.execute("SELECT 1 FROM bindings WHERE actor=? AND host_session_ref<>'' AND state='active'"
                            " AND revoked_at IS NULL", (actor,)).fetchone() is not None

    @classmethod
    def _unit_hold(cls, conn, unit):
        """Why mail wakes nobody at this address now: the position is "vacant", or every session that carries it
        is "paused" or "quota_blocked", or "checks_own_mail" because Office has no way to wake it.

        None when one of them can be woken, or when a person has no session. The only place that decides it."""
        active = "SELECT binding_id, generation, host_session_ref FROM bindings WHERE state='active' AND revoked_at IS NULL"
        rows, position = [], cls._is_position_address(conn, unit)
        if position:
            rows = [row for row in conn.execute(active + " AND binding_id=?", (unit,)) if row["host_session_ref"]]
        if not rows:
            people = cls._live_holders(conn, unit) if position else [unit]
            if not people:
                return "vacant"
            rows = conn.execute(active + " AND actor IN (SELECT value FROM json_each(?))", (json.dumps(people),)).fetchall()
        sessions = [row for row in rows if row["host_session_ref"]]
        wakeable = [row for row in sessions if not host_discovery.checks_own_mail(row["host_session_ref"])]
        if sessions and not wakeable:
            return "checks_own_mail"
        states = [worker.quota_state(conn, row["binding_id"], row["generation"]) for row in wakeable]
        if not states or not all(state["blocked"] for state in states):
            return None
        return "paused" if any(state.get("paused") for state in states) else "quota_blocked"

    @classmethod
    def _held_units(cls, conn, units):
        """For a sender's receipt: who gets the letter only later, and why."""
        held = {}
        for unit in units:
            if hold := cls._unit_hold(conn, unit):
                held.setdefault({"quota_blocked": "out_of_quota"}.get(hold, hold), []).append(unit)
        return held

    @classmethod
    def _responder_available(cls, conn, name):
        """Whether mail to `name` wakes someone now: not vacant, not out of quota, not paused."""
        if cls._unit_hold(conn, name):
            return False
        return cls._is_position_address(conn, name) or conn.execute(
            "SELECT 1 FROM bindings WHERE actor=? AND state='active' AND revoked_at IS NULL",
            (name,)).fetchone() is not None

    # ---------------------------------------------------------------- What an alert is, and whom it is about
    @staticmethod
    def _letter_head(conn, letter_id):
        """What tells one kind of letter from another; None when there is no such letter."""
        return conn.execute("SELECT from_actor, meta_json FROM letters WHERE letter_id=?",
                            (letter_id,)).fetchone() if isinstance(letter_id, str) else None

    @classmethod
    def _is_incident(cls, row):
        """Whether Office wrote this letter because something went wrong with a session or its mail."""
        return cls._system_kind(row) in _INCIDENT_NOTICES

    @classmethod
    def _is_supervision(cls, row):
        """Whether Office wrote this letter to have its reader step in for somebody else."""
        return bool(row) and cls._system_kind(row) in _SUPERVISION_NOTICES

    @classmethod
    def _is_session_alert(cls, row):
        """Whether this is one of Office's alerts about a session, which reads the same to whoever gets it."""
        return bool(row) and cls._system_kind(row) in _SESSION_ALERTS

    @classmethod
    def _nothing_to_chase(cls, row, *, reason=None):
        """Left unread, this letter is nobody else's concern: a notice that only has to be read.

        A session that is paused or checks its own mail keeps its own letters too. Only trouble it was told about as a
        supervisor, or blocked Work, moves on."""
        system = cls._system_kind(row) if row else None
        if reason in ("paused", "checks_own_mail"):
            return not cls._is_supervision(row)
        return system in _READ_ONLY_SYSTEMS

    @classmethod
    def _supervision_subject(cls, conn, letter_id):
        """Whom one of Office's supervision letters is about. Unreceived, it is never passed on to them."""
        row = cls._letter_head(conn, letter_id)
        if not cls._is_supervision(row):
            return ()
        kind, meta = cls._system_kind(row), letter_meta(row["meta_json"])
        route = meta.get("monitor_route")
        about = [meta.get("about"), route.get("actor") if isinstance(route, dict) else None]
        if kind in ("work.blocked", "work.cycle_issue") and (work_ref := cls._notice_work_ref(row["meta_json"])):
            work = conn.execute("SELECT assignee_ref FROM work WHERE work_ref=?", (work_ref,)).fetchone()
            about.append(work and work["assignee_ref"])
        if not any(about) and kind in ("idle.work", "turn.interrupted") and isinstance(meta.get("fact_key"), str):
            # Written before these letters said whom they are about: the session that still holds the fact.
            about.extend(actor for (actor,) in conn.execute(
                "SELECT b.actor FROM bindings b JOIN binding_state s ON s.binding_id=b.binding_id"
                " AND s.generation=b.generation AND s.key='turn_monitor' AND json_valid(s.value_json)"
                " JOIN json_each(s.value_json, ?) e WHERE e.key=?",
                ("$.idle_facts" if kind == "idle.work" else "$.interruption_facts", meta["fact_key"])))
        return tuple(dict.fromkeys(who for who in about if isinstance(who, str) and who))

    @classmethod
    def _session_alert_ref(cls, conn, row):
        """The alert about a session this letter is, or passes on; None for any other letter."""
        ref = row["letter_id"]
        if alert := cls._delivery_alert_origin(row):
            ref = alert.get("ref")
            row = cls._letter_head(conn, ref)
        return ref if cls._is_session_alert(row) else None

    @classmethod
    def _session_alert_about(cls, conn, row):
        """The session an alert, or a copy passed on, is about; None for any other letter."""
        ref = cls._session_alert_ref(conn, row)
        return next(iter(cls._supervision_subject(conn, ref)), None) if ref else None

    # ---------------------------------------------------------------- A session is in trouble
    def _session_alert(self, conn, key, kind, actor, boxes, works, fact, *, fields=(), **letter):
        """Every alert about a session goes out here: what happened, the Work it could do now, and the same two
        answers for whoever reads it (`_answer_stop`)."""
        subject, body, need = self._session_alert_text(conn, key, boxes[0], actor, works, fields)
        return self.system_letter(boxes=boxes, conn=conn, subject=subject, body=body, need=need,
                                  kind=kind, fact_key=fact, about=actor, **letter)

    def _session_alert_text(self, conn, key, box, actor, works, fields=()):
        said, asks = self.notice_text(box, key), self.notice_text(box, 'session_alert')
        shown = {**dict(fields), 'actor': self._shown_as(conn, actor), 'works': ', '.join(works) or asks['none']}
        return (said['subject'].format(**shown), said['body'].format(**shown) + '\n' + asks['body'].format(**shown),
                asks['need'])

    def _alert_shown(self, conn, letter_id, box):
        """The text a mailbox shows for a letter now, with what was refreshed in it."""
        row = conn.execute(
            "SELECT l.subject, l.need, l.body, l.body_sha256, l.meta_json, s.content_override_json, s.content_version"
            " FROM letters l JOIN letter_states s USING (letter_id) WHERE s.letter_id=? AND s.box=?",
            (letter_id, box)).fetchone()
        return self._letter_content(row, row)['body'] if row else ''

    def _restate_alert(self, conn, ref, box, body, at):
        """An alert nobody has read says what is true now, and so do the copies passed on."""
        shown = self._alert_shown(conn, ref, box)
        if shown == body:
            return
        copies = [(copy['letter_id'], copy['box'], text.replace(shown, body)) for copy in self._passed_on(conn, box, refs=[ref])
                  if copy['state'] != 'archived' and shown in (text := self._alert_shown(conn, copy['letter_id'], copy['box']))]
        for letter_id, reader, text in ((ref, box, body), *copies):
            conn.execute(
                "UPDATE letter_states SET content_override_json=json_set(CASE WHEN"
                " json_valid(content_override_json) THEN content_override_json ELSE '{}' END,"
                " '$.body', ?), content_version=COALESCE(content_version, 1)+1, updated_at=?"
                " WHERE letter_id=? AND box=?", (text, self._now(at), letter_id, reader))

    def _notify_tool(self, conn, row):
        binding = conn.execute("SELECT actor FROM bindings WHERE binding_id=? AND generation=? AND state='active' AND revoked_at IS NULL",
                               (row['binding_id'], row['binding_gen'])).fetchone()
        if not binding:
            return None
        actor = binding['actor']
        boxes, route, works = self._monitor_recipients(conn, actor)
        if not boxes:
            return None
        fact = 'tool:%s#%s' % (row['due_key'], row['version'])
        return self._session_alert(conn, 'tool_stall', 'tool.due', actor, boxes, works, fact,
                                        letter_id='tool-' + hashlib.sha256(fact.encode()).hexdigest()[:24],
                                        monitor_route=route)['letter_id']

    @staticmethod
    def _quota_letter_id(binding_id, generation, episode):
        return f"quota-{binding_id.replace('/', '_')}-{generation}-{episode}"

    def _notify_quota(self, conn, actor, binding, episode, status, limit_window, now_ts):
        """Returns the letter, or None when there is nobody to tell."""
        boxes, route, works = self._monitor_recipients(conn, actor, now_ts)
        if not boxes:
            return None
        letter_id = self._quota_letter_id(*binding, episode)
        self._session_alert(conn, 'quota', 'quota.exhausted', actor, boxes, works, letter_id,
                            fields={'status': 'unknown' if status is None else status, 'window': limit_window or 'unknown'},
                            letter_id=letter_id, now_ts=now_ts, monitor_route=route)
        return letter_id

    def _notify_turn_failure(self, conn, actor, binding, state, reason, status, now_ts):
        boxes, route, works = self._monitor_recipients(conn, actor, now_ts)
        if not boxes:
            return
        if state.get('failure_fact') and all(self._alert_stands(conn, state['failure_fact'], box) for box in boxes):
            return                              # whoever is responsible now has been told and has not answered yet
        if route is None:
            units = dict.fromkeys([actor, *self._carried_position_units(conn, binding[0])])
            if not any(letter for unit in units for letter in self._pending_reply_letters(
                    conn, unit, include_approvals=True)):
                return
        episode = int(state.get('episode', 0)) + 1
        fact = 'turn-failure-' + hashlib.sha256(('%s:%s:%s' % (*binding, episode)).encode()).hexdigest()[:24]
        state.update(episode=episode, failure_fact=fact)
        # The host's category, never its message: that can hold private details. "unknown" tells nobody anything.
        known = isinstance(reason, str) and re.fullmatch(r'(?!(?:unknown|other)$)[A-Za-z][A-Za-z0-9_.-]{0,63}', reason)
        parts = [reason] if known else []
        if type(status) is int and 100 <= status <= 599:
            parts.append(f'HTTP {status}')
        label = f" ({', '.join(parts)})" if parts else ''
        self._session_alert(conn, 'turn_failed', 'turn.failed', actor, boxes, works, fact, fields={'reason': label},
                            letter_id=fact, now_ts=now_ts, monitor_route=route)

    def _record_interruption(self, conn, actor, binding, state, turn, at, items, now_ts):
        managers = self._monitor_work_managers(conn, items, actor)
        responsibilities = {manager: {item['work_ref']: self._idle_fingerprint(item) for item in items
                                      if item['project_ref'] in projects}
                            for manager, projects in managers.items()}
        previous = state.get('interruption_facts') if isinstance(state.get('interruption_facts'), dict) else {}
        facts, requeue = {}, []
        for fact, record in previous.items():
            if not isinstance(record, dict) or not isinstance(record.get('works'), dict) or not isinstance(record.get('turns'), dict):
                continue
            manager = record.get('manager')
            current = responsibilities.get(manager, {})
            matching = {ref: signature for ref, signature in record['works'].items() if current.get(ref) == signature}
            if not matching or not self._alert_stands(conn, fact, manager):
                continue                        # nothing of it is left, or it was answered: the next one is news
            record['works'] = matching
            record['turns'][turn] = at
            record['turns'] = dict(sorted(record['turns'].items(), key=lambda item: (item[1], item[0]))[-32:])
            facts[fact] = record
            requeue.append((fact, manager))
            for ref in matching:
                current.pop(ref, None)
        for manager, works in responsibilities.items():
            if not works:
                continue
            episode = int(state.get('episode', 0)) + 1
            fact = 'turn-interruption-' + hashlib.sha256(('%s:%s:%s:%s' % (*binding, episode, manager)).encode()).hexdigest()[:24]
            state['episode'] = episode
            facts[fact] = {'manager': manager, 'works': works, 'turns': {turn: at}}
            self._session_alert(conn, 'turn_interrupted', 'turn.interrupted', actor, [manager], sorted(works), fact,
                                letter_id=fact, now_ts=now_ts)
        state['interruption_facts'] = facts
        state['interruption_visible'] = bool(facts)
        return requeue

    def _monitor_idle_due(self, conn, row, actor, at):
        binding = (row['binding_id'], row['binding_gen'])
        state = self._monitor_state(conn, binding)
        payload = row['payload']
        if (not state.get('idle_turn') or state.get('active') or state['idle_turn'] != payload.get('turn')
                or state.get('at') != payload.get('idle_at')):
            delivery_due.clear(conn, 'idle_work', row['subject_ref'], now_ts=at)
            return {'decision': 'stale'}
        if worker.quota_blocked(conn, *binding):
            delivery_due.fire(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
            return {'decision': 'quota_blocked'}
        if any(selection.pending_delivery_count(conn, unit) for unit in work_result.principals(conn, actor)):
            # A letter is about to wake it, for instance with Work it was just given. Undelivered mail has its own alert.
            delivery_due.fire(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
            return {'decision': 'mail_waiting'}
        runnable = work_runnable.runnable_work(
            conn, actor, person=self._request_person(conn, actor), now_ts=at)
        managers = self._monitor_work_managers(conn, runnable['items'], actor)
        delivery_due.fire(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
        # Everything since the last long stop is one stretch of work; a report in it already told the manager.
        since = row['last_fired_at'] or state.get('started_ts')
        if runnable['count'] and managers:
            state['idle_facts'] = {}
            old = state.get('idle_reported') if isinstance(state.get('idle_reported'), dict) else {}
            reported, reactivated, sent = {}, {}, False
            turn = state['idle_turn']
            for manager, owned_projects in managers.items():
                if self._reported_since(conn, actor, manager, owned_projects, since):
                    continue
                prior = old.get(manager) if isinstance(old.get(manager), dict) else {}
                previous = {entry['fact'] for entry in prior.values()
                            if isinstance(entry, dict) and entry.get('fact')}
                works = sorted(item['work_ref'] for item in runnable['items'] if item['project_ref'] in owned_projects)
                unread = [letter['letter_id'] for letter in conn.execute(
                    "SELECT s.letter_id FROM letter_states s JOIN letters l USING (letter_id)"
                    " WHERE s.box=? AND s.letter_id IN (SELECT value FROM json_each(?))"
                    " AND s.state<>'archived' AND s.accepted_at IS NULL ORDER BY l.created_at, l.rowid",
                    (manager, json.dumps(sorted(previous))))] if previous else []
                # The user's own mailbox shows a letter in the App and on the phone as it arrives, and a copy passed
                # on may have been taken in: then somebody knows of the earlier stop, and this one is news to them.
                known = unread and (manager == self._request_user() or any(
                    copy['accepted_at'] is not None or copy['state'] == 'archived'
                    for copy in self._passed_on(conn, manager, refs=unread)))
                if known:
                    for earlier in unread:
                        self._settle_session_alert(conn, earlier, [manager], at)
                    unread = []
                if unread:
                    # Nobody has read the earlier alert: it stands, with its age and the copies passed on, and says
                    # what is undone now. One a host may already have taken in comes before any duplicate.
                    uncertain = selection.unresolved_refs(conn, manager, only=unread)
                    fact = next((ref for ref in unread if ref in uncertain), unread[0])
                    reactivated[manager] = fact
                    self._restate_alert(
                        conn, fact, manager, self._session_alert_text(conn, 'idle_work', manager, actor, works)[1], at)
                else:
                    source = canonical_json([*binding, manager, turn])
                    fact = 'idle-work-' + hashlib.sha256(source.encode()).hexdigest()[:24]
                    notice = self._session_alert(conn, 'idle_work', 'idle.work', actor, [manager], works, fact,
                                                 letter_id=fact, now_ts=at)
                    sent = sent or not notice.get('deduplicated')
                state['idle_facts'][fact] = manager
                # One generic alert covers the current runnable Work for this manager.
                reported[manager] = {
                    item['work_ref']: {'fingerprint': self._idle_fingerprint(item), 'fact': fact}
                    for item in runnable['items'] if item['project_ref'] in owned_projects}
            state['idle_reported'] = reported
            self._save_monitor(conn, binding, state, at)
            for manager, ref in reactivated.items():
                if selection.candidates(conn, manager, only={ref}):
                    self._arm_batch_due(conn, [{'box': manager}], touched=[manager], now_ts=at)
            return {'decision': 'notify' if sent else 'unchanged'}
        return {'decision': 'no_work'}

    def _reported_since(self, conn, actor, manager, projects, since):
        """Whether this session wrote to the manager or delivered Work in their projects since then.

        A letter the manager has answered no longer counts: the session went on from there."""
        if type(since) not in (int, float):
            return False
        since = self._now(since)
        holder = conn.execute("SELECT holder FROM position_holders WHERE position=?", (manager,)).fetchone()
        person = holder[0] if holder and holder[0] else manager
        boxes, units = {manager} | work_result.principals(conn, person), work_result.principals(conn, actor)
        return conn.execute(
            "SELECT EXISTS(SELECT 1 FROM letters l JOIN letter_states s USING (letter_id)"
            "  WHERE l.from_actor IN (SELECT value FROM json_each(?1)) AND l.created_at>=?2"
            "  AND s.box IN (SELECT value FROM json_each(?3))"
            "  AND COALESCE(s.category,'to')='to' AND COALESCE(l.need,'')<>'FYI' AND s.state_reason IS NOT 'replied')"
            " OR EXISTS(SELECT 1 FROM subs b JOIN work w USING (work_ref)"
            "  WHERE b.submitted_by IN (SELECT value FROM json_each(?1)) AND b.created_at>=?2 AND b.final=1"
            "  AND w.project_ref IN (SELECT value FROM json_each(?4)))",
            (json.dumps(sorted(units)), since, json.dumps(sorted(boxes)), json.dumps(sorted(projects)))).fetchone()[0] == 1

    @staticmethod
    def _idle_fingerprint(item):
        return canonical_json([item.get('work_ref'), item.get('version'), item.get('action'), item.get('sub_ref')])

    # ---------------------------------------------------------------- Mail nobody has received is passed on
    _DELIVERY_ALERT_TIMEOUT = 20 * 60

    def _warn_blocked(self, conn, unit, at, reason=None, *, plan=None, window=None, cfg=None):
        """Escalate overdue blocked delivery to the current authorized manager without alert storms."""
        cfg = cfg or self._config()
        if window is None:
            window, _ = self._selection_timing(conn, cfg)
        operator = self._request_user()
        if plan is None:
            _, batch = self._selection_timing(conn, cfg)
            plan = selection.select(conn, unit, window=window, batch=batch, now=at)
        unresolved = selection.unresolved_refs(conn, unit)
        refs = list(dict.fromkeys([*(plan.get("deliver") or ()),
                                   *selection.formal_refs(conn, unit, unresolved, now=at)]))
        if not refs:
            return
        overdue = []
        threshold = window + self._DELIVERY_ALERT_TIMEOUT
        for ref in refs:
            row = conn.execute(
                "SELECT created_at, from_actor, meta_json FROM letters WHERE letter_id=?", (ref,)).fetchone()
            sent = selection._epoch(row["created_at"]) if row else None
            if reason == "quota_blocked" and row and self._system_kind(row) == "session.continue":
                continue                    # Whoever said "carry on" knows it is out of quota: it will when it recovers.
            if sent is not None and at - sent >= threshold:
                overdue.append((sent, ref, row))
        if not overdue:
            return
        overdue.sort(key=lambda item: (item[0], item[1]))
        incidents = []
        seen_incidents = set()
        for _sent, ref, row in overdue:
            alert = self._delivery_alert_origin(row)
            if alert is not None:
                # Never escalate a Boss fallback alert or wrap a supervision alert inside another alert.
                if alert.get("fallback"):
                    continue
                orig_unit, orig_ref = alert.get("unit"), alert.get("ref")
                if not isinstance(orig_unit, str) or not orig_unit or not isinstance(orig_ref, str) or not orig_ref:
                    continue
                if (orig_unit, orig_ref) in seen_incidents:
                    continue
                if orig_ref not in selection.formal_refs(conn, orig_unit, (orig_ref,), now=at, _seen_alerts=(ref,)):
                    continue
                orig_reason = ("vacant" if not self.due_consumers(conn, orig_unit)
                               else self._unit_hold(conn, orig_unit) or "normal")
                seen_incidents.add((orig_unit, orig_ref))
                incidents.append((orig_unit, orig_ref, orig_reason))
            else:
                if (unit == operator or (unit, ref) in seen_incidents or self._nothing_to_chase(row, reason=reason)
                        or self._skip_absent_approver(conn, unit, ref, at)):
                    continue
                seen_incidents.add((unit, ref))
                incidents.append((unit, ref, reason))
        if not incidents:
            return
        def own_matter(ref):
            # An alert about a session is passed on as itself; the rest of a mailbox's waiting mail shares one letter.
            return self._is_session_alert(self._letter_head(conn, ref))

        grouped = {}
        for orig_unit, orig_ref, orig_reason in incidents:
            route = self._delivery_alert_route(
                conn, orig_unit, at, orig_ref=orig_ref, window=window, operator=operator)
            for recipient in route["targets"]:
                grouped.setdefault((orig_unit, recipient, route["fallback"], orig_ref if own_matter(orig_ref) else None),
                                   []).append((orig_ref, orig_reason))
        operator_has_host = self._has_host(conn, operator)
        for (orig_unit, recipient, fallback, own), items in grouped.items():
            target_set = {orig_ref for orig_ref, _ in items}
            first_ref, first_reason = items[0]
            first_project = self._delivery_alert_work_project(conn, first_ref)
            active = []
            for row in self._passed_on(conn, orig_unit, box=recipient):
                if bool(row["fallback"]) != fallback:
                    continue
                ex_ref = row["ref"]
                if ex_ref in target_set:
                    active.append(row)
                    continue
                if own or not isinstance(ex_ref, str) or own_matter(ex_ref):
                    continue
                if (isinstance(ex_ref, str) and ex_ref
                        and self._delivery_alert_work_project(conn, ex_ref) == first_project
                        and ex_ref in selection.formal_refs(conn, orig_unit, (ex_ref,), now=at)):
                    active.append(row)
            if active:
                if (any(row["state"] == "delivered" and row["accepted_at"] is None for row in active)
                        and (recipient != operator or operator_has_host)):
                    row = delivery_due.get(conn, delivery_due.due_key("batch", recipient))
                    if not row or row["state"] != "armed":
                        self._arm_batch_due(
                            conn, [{"box": recipient}], touched=[recipient], now_ts=at)
                continue
            if first_reason != "vacant" and selection.unresolved_refs(conn, orig_unit, only=(first_ref,)):
                first_reason = "unclear"        # Cut off on its way: nothing sends it again.
            self._warn_unaccepted(conn, orig_unit, first_ref, recipient, at, first_reason, fallback=fallback)

    def _warn_unaccepted(self, conn, unit, ref, recipient, at, reason=None, *, fallback=False):
        if not recipient or recipient == unit:
            return
        suffix, fields = {"vacant": "_vacant", "quota_blocked": "_quota", "unclear": "_unclear"}.get(reason, ""), {"unit": unit, "ref": ref}
        orig = conn.execute("SELECT from_actor, meta_json, subject, body, need FROM letters WHERE letter_id=?", (ref,)).fetchone()
        if self._is_session_alert(orig):
            # The reader cannot open another mailbox, and what needs doing is the matter itself.
            suffix = "_passed"
            fields.update(title=orig["subject"], text=self._alert_shown(conn, ref, unit) or orig["body"],
                          need=orig["need"] or "")
        fact_key = f"delivery-unconfirmed:{unit}:{ref}"
        letter_id = self._delivery_alert_letter_id(unit, ref, recipient)
        self.notice_letter(
            "delivery_unconfirmed" + suffix, [recipient],
            fields, conn=conn, letter_id=letter_id,
            kind="delivery.unconfirmed", fact_key=fact_key, now_ts=at,
            delivery_alert={"unit": unit, "ref": ref, "fallback": bool(fallback)},
        )

    @staticmethod
    def _delivery_alert_letter_id(unit, ref, recipient):
        return "delivery-unconfirmed-" + hashlib.sha256(f"{unit}\0{ref}\0{recipient}".encode()).hexdigest()[:24]

    @classmethod
    def _passed_on(cls, conn, unit, *, refs=None, box=None, waiting=False):
        """The letters that passed this mailbox's mail on, one row for each reader: only about `refs`, only to `box`,
        only those still `waiting` to be received."""
        only = [(" AND json_extract(l.meta_json,'$.delivery_alert.ref') IN (SELECT value FROM json_each(?))", refs and json.dumps(refs)),
                (" AND s.box=?", box)]
        return conn.execute(
            "SELECT s.letter_id, s.box, s.state, s.accepted_at, l.created_at,"
            " json_extract(l.meta_json,'$.delivery_alert.ref') AS ref,"
            " COALESCE(json_extract(l.meta_json,'$.delivery_alert.fallback'), 0) AS fallback"
            " FROM letters l JOIN letter_states s USING (letter_id) WHERE l.from_actor=? AND json_valid(l.meta_json)"
            " AND json_extract(l.meta_json,'$.system')='delivery.unconfirmed'"
            " AND json_extract(l.meta_json,'$.delivery_alert.unit')=?" + "".join(sql for sql, value in only if value)
            + (" AND s.state='delivered' AND s.accepted_at IS NULL" if waiting else ""),
            (cls.SYSTEM_MAIL_SENDER, unit, *(value for _, value in only if value))).fetchall()

    @classmethod
    def _delivery_alert_origin(cls, row):
        """Return trusted delivery.unconfirmed metadata dict for a system supervision letter, else None."""
        if not row or cls._system_kind(row) != "delivery.unconfirmed":
            return None
        alert = letter_meta(row["meta_json"]).get("delivery_alert")
        return alert if isinstance(alert, dict) else {}

    @classmethod
    def _delivery_alert_work_project(cls, conn, letter_id):
        """Authoritative project_ref for a trusted Work notice, or None."""
        row = cls._letter_head(conn, letter_id)
        if not row or cls._system_kind(row) not in (*_WORK_NOTICE_SYSTEMS, "session.continue"):
            return None
        work_ref = cls._notice_work_ref(row["meta_json"])
        if not work_ref:
            return None
        work = conn.execute("SELECT project_ref FROM work WHERE work_ref=?", (work_ref,)).fetchone()
        return work["project_ref"] if work and work["project_ref"] else None

    @classmethod
    def _delivery_alert_window(cls, conn, window=None):
        if window is not None:
            return float(window)
        active = cls._active_txn_core() if hasattr(cls, "_active_txn_core") else None
        if active is not None:
            return float(active._selection_timing(conn)[0])
        saved = conn.execute("SELECT v FROM meta WHERE k='delivery_batch_window_seconds'").fetchone()
        if saved is not None:
            return float(int(saved[0]))
        from policy_snapshot import resolve_timing
        return float(resolve_timing(None)["normal_window"])

    @classmethod
    def _delivery_alert_route(cls, conn, unit, now_ts=None, *, orig_ref=None, window=None, operator=None,
                              _seen_alerts=()):
        """Shared routing and deliverability rule for delivery.unconfirmed generation and re-validation."""
        now = time.time() if now_ts is None else float(now_ts)
        win = cls._delivery_alert_window(conn, window)
        op = cls._delivery_alert_operator(operator)
        project, superiors = cls._command_scope(conn, unit)
        subject = cls._supervision_subject(conn, orig_ref)
        alert = subject and cls._is_session_alert(cls._letter_head(conn, orig_ref))
        chain = cls._chain_of_command(conn, cls._delivery_alert_work_project(conn, orig_ref) or project, first=superiors,
                                      about=(unit, *subject), operator=op,
                                      trouble=subject[0] if alert else None)
        managers = [name for tier, name in chain if tier != cls.USER]
        if cls._delivery_boss_taken_over(conn, unit, orig_ref, op):
            return {"managers": managers, "fallback": True, "boss_taken": True,
                    "targets": [op] if op and op != unit else [], "operator": op}
        # One at a time: the next in command once the one before has not answered, and the user last.
        target = cls._next_in_command(conn, [name for _, name in chain], operator=op, skip=lambda name:
                                      cls._delivery_manager_timed_out(conn, name, unit, orig_ref, now, win, _seen_alerts=_seen_alerts))
        return {"managers": managers, "fallback": target in (None, op), "boss_taken": False,
                "targets": [target] if target else [], "operator": op}

    @classmethod
    def _delivery_manager_timed_out(cls, conn, manager, orig_unit, orig_ref, now_ts, window, *, _seen_alerts=()):
        """True when `manager`'s unaccepted supervision letter for this blocked unit reached the existing timeout."""
        rows = [row for row in cls._passed_on(conn, orig_unit, box=manager, waiting=True) if not row["fallback"]]
        if not rows:
            return False
        seen = frozenset(_seen_alerts)
        orig_project = cls._delivery_alert_work_project(conn, orig_ref)
        threshold = float(window) + cls._DELIVERY_ALERT_TIMEOUT
        for row in rows:
            sent = selection._epoch(row["created_at"])
            if sent is None or float(now_ts) - sent < threshold:
                continue
            d_ref = row["ref"]
            if not isinstance(d_ref, str) or not d_ref:
                continue
            if d_ref != orig_ref and cls._delivery_alert_work_project(conn, d_ref) != orig_project:
                continue
            if d_ref in selection.formal_refs(conn, orig_unit, (d_ref,), now=now_ts, _seen_alerts=seen | {row["letter_id"]}):
                return True
        return False

    @classmethod
    def _delivery_boss_taken_over(cls, conn, unit, orig_ref, operator):
        """True when Boss already accepted the fallback supervision letter for this original blocked root."""
        if not operator or not unit or not orig_ref:
            return False
        boss_id = cls._delivery_alert_letter_id(unit, orig_ref, operator)
        return conn.execute(
            "SELECT 1 FROM letters l JOIN letter_states s ON s.letter_id=l.letter_id"
            " WHERE l.letter_id=? AND l.from_actor=? AND s.box=?"
            " AND s.accepted_at IS NOT NULL AND json_valid(l.meta_json)"
            " AND json_extract(l.meta_json,'$.system')='delivery.unconfirmed'"
            " AND COALESCE(json_extract(l.meta_json,'$.delivery_alert.fallback'), 0)=1",
            (boss_id, cls.SYSTEM_MAIL_SENDER, operator)).fetchone() is not None

    @classmethod
    def _delivery_takeover_fact(cls, row, facts, box, operator, state=None):
        """A current, unaccepted fallback alert in the operator's own box, or False.

        `_derived_alerts` is the same routing/revalidation result that the mail facts already use;
        this only exposes whether the App may offer its one takeover action. A single-letter read
        keeps the letter row and the recipient state in separate rows, so accept the state row explicitly.
        """
        status = state if state is not None else row
        if (not operator or box != operator or status["state"] != "delivered"
                or status["accepted_at"] is not None):
            return False
        alert = cls._delivery_alert_origin(row)
        if not alert or alert.get("fallback") is not True:
            return False
        unit, ref = alert.get("unit"), alert.get("ref")
        if not isinstance(unit, str) or not unit or not isinstance(ref, str) or not ref:
            return False
        if row["letter_id"] != cls._delivery_alert_letter_id(unit, ref, operator):
            return False
        return bool((facts or {}).get("_derived_alerts", {}).get(row["letter_id"]))

    # ---------------------------------------------------------------- Whether it still stands, and the answer
    @classmethod
    def _standing_alerts(cls, conn, incidents, chain, *, box, now, operator, _seen_alerts=()):
        """Which of these alerts still hold: {letter: the native session it is about, or ""}. `incidents` maps a letter
        to its metadata, `chain` is who supervises a project. All of one kind are looked up together."""
        origins, monitor_routes = {}, {}
        # A letter about a silent model is history only: nothing is looked up for it.
        tools, quotas, failures, interruptions, idle, delivery_alerts = {}, {}, {}, {}, {}, {}
        for ref, meta in incidents.items():
            kind, fact = meta["system"], meta.get("fact_key")
            if kind == "delivery.unconfirmed":
                delivery_alerts[ref] = meta.get("delivery_alert")
                continue
            route = meta.get('monitor_route')
            if isinstance(route, dict) and kind in ('tool.due', 'quota.exhausted', 'turn.failed'):
                monitor_routes[ref] = route
            if not isinstance(fact, str):
                continue
            if kind == "tool.due" and (identity := delivery_due.tool_alert_version(fact)):
                tools[ref] = identity
            elif kind == "quota.exhausted":
                quotas[ref] = fact
            elif kind == "turn.failed":
                failures[ref] = fact
            elif kind == "turn.interrupted":
                interruptions[ref] = fact
            elif kind == "idle.work":
                idle[ref] = fact
        runnable_by_actor = {}

        def runnable_items(actor):
            if actor not in runnable_by_actor:
                runnable_by_actor[actor] = work_runnable.runnable_work(conn, actor, person=cls._request_person(conn, actor))['items']
            return runnable_by_actor[actor]

        def supervises(recipient, projects, tiers=(True, False)):
            return any(chain(project).get(recipient) in tiers for project in projects)

        def record_origins(refs, matches):
            origins.update({ref: matches[fact] for ref, fact in refs.items() if fact in matches})

        def ids(refs):
            return (json.dumps(sorted(set(refs.values()))),)

        if tools:
            rows = conn.execute(
                "SELECT d.due_key,d.version,b.host_session_ref FROM due d JOIN bindings b"
                " ON b.binding_id=d.binding_id AND b.generation=d.binding_gen"
                " WHERE d.state='fired' AND b.state='active' AND b.revoked_at IS NULL"
                " AND d.due_key IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted({key for key, _ in tools.values()})),))
            record_origins(tools, {(key, str(version)): session for key, version, session in rows})
        if failures:
            rows = conn.execute(
                "SELECT json_extract(s.value_json,'$.failure_fact'),b.host_session_ref"
                " FROM bindings b JOIN binding_state s"
                " ON s.binding_id=b.binding_id AND s.generation=b.generation AND s.key='turn_monitor'"
                " WHERE b.state='active' AND b.revoked_at IS NULL AND json_valid(s.value_json)"
                " AND json_extract(s.value_json,'$.failure_fact') IN (SELECT value FROM json_each(?))", ids(failures))
            record_origins(failures, dict(rows))

        # Idle and interruption notices both depend on current Work and manager authority.
        # A session can have several notices in the same projection, so read its quota once.
        blocked = {}
        for kind, refs in (('interruption_facts', interruptions), ('idle_facts', idle)):
            if not refs:
                continue
            relevant = conn.execute(
                "SELECT b.actor,b.binding_id,b.generation,b.host_session_ref,s.value_json,e.key AS fact,e.value AS record"
                " FROM bindings b JOIN binding_state s ON s.binding_id=b.binding_id AND s.generation=b.generation"
                " AND s.key='turn_monitor' JOIN json_each(s.value_json, ?) e"
                " WHERE b.state='active' AND b.revoked_at IS NULL AND json_valid(s.value_json)"
                " AND e.key IN (SELECT value FROM json_each(?))", ('$.' + kind, *ids(refs)))
            valid = {}
            for row in relevant:
                binding = (row['binding_id'], row['generation'])
                if binding not in blocked:
                    blocked[binding] = worker.quota_blocked(conn, *binding)
                if blocked[binding]:
                    continue
                state = json.loads(row['value_json'])
                if kind == 'interruption_facts':
                    try:
                        record = json.loads(row['record'])
                    except (TypeError, ValueError):
                        continue
                    if (state.get('active') or state.get('outcome') != 'interrupted' or not state.get('interruption_visible')
                            or not isinstance(record, dict) or not isinstance(record.get('works'), dict)
                            or not isinstance(record.get('turns'), dict) or state.get('turn') not in record['turns']):
                        continue
                    manager = record.get('manager')
                    projects = {item['project_ref'] for item in runnable_items(row['actor'])
                                if record['works'].get(item['work_ref']) == cls._idle_fingerprint(item)}
                else:
                    manager = row['record']
                    reported = state.get('idle_reported')
                    entries = reported.get(manager) if isinstance(reported, dict) else None
                    if not isinstance(entries, dict):
                        continue
                    projects = {item['project_ref'] for item in runnable_items(row['actor'])
                                if (isinstance(entry := entries.get(item['work_ref']), dict)
                                    and entry.get('fact') == row['fact']
                                    and entry.get('fingerprint') == cls._idle_fingerprint(item))}
                if supervises(manager, projects):
                    valid[row['fact']] = row['host_session_ref']
            record_origins(refs, valid)

        if quotas:
            rows = conn.execute(
                "SELECT b.host_session_ref,b.binding_id,b.generation,json_extract(s.value_json,'$.episode')"
                " FROM bindings b JOIN binding_state s"
                " ON s.binding_id=b.binding_id AND s.generation=b.generation AND s.key='quota'"
                " WHERE b.state='active' AND b.revoked_at IS NULL AND json_valid(s.value_json)"
                " AND json_type(s.value_json,'$.blocked')='true'")
            record_origins(quotas, {cls._quota_letter_id(*episode): session for session, *episode in rows})
        for ref, route in monitor_routes.items():
            if ref not in origins:
                continue
            actor = route.get('actor')
            routed = route.get('projects')
            projects = routed.get(box) if isinstance(routed, dict) else None
            if not isinstance(actor, str) or not actor or not isinstance(projects, list):
                del origins[ref]
                continue
            current = set(projects) & {item['project_ref'] for item in runnable_items(actor)}
            if not supervises(box, current):
                del origins[ref]
        if delivery_alerts:
            seen = frozenset(_seen_alerts)
            routes = {}
            for ref, alert in delivery_alerts.items():
                if ref in seen or not isinstance(alert, dict):
                    continue
                unit, orig_ref = alert.get("unit"), alert.get("ref")
                if not isinstance(unit, str) or not unit or not isinstance(orig_ref, str) or not orig_ref:
                    continue
                if orig_ref not in selection.formal_refs(conn, unit, (orig_ref,), now=now, _seen_alerts=seen | {ref}):
                    continue
                key = (unit, orig_ref)
                if key not in routes:
                    routes[key] = cls._delivery_alert_route(
                        conn, unit, now, orig_ref=orig_ref, operator=operator,
                        _seen_alerts=seen | {ref})
                route = routes[key]
                if alert.get("fallback"):
                    op = route["operator"]
                    op_ok = (box is None or op is None or box == op)
                    authorized = op_ok and route["fallback"]
                else:
                    managers = set(route["managers"])
                    authorized = (not route["boss_taken"]) and (
                        (box in managers) if box is not None else bool(managers))
                if authorized:
                    origins[ref] = ""
        return origins

    def _alert_stands(self, conn, letter_id, box):
        """Whether this alert is still in that mailbox: not answered, not put away."""
        return conn.execute("SELECT 1 FROM letter_states WHERE letter_id=? AND box=? AND state<>'archived'",
                            (letter_id, box)).fetchone() is not None

    @classmethod
    def _stop_alert(cls, conn, row, facts, reader, operator=None, actor=None):
        """What a current alert about a session leaves its reader to decide: the session, its own Work still
        undone in the projects the reader answers for, and what waits there for its review. None otherwise.

        The same for every such alert, and for one passed on, whose new reader decides in the same way."""
        if not (facts or {}).get("_derived_alerts", {}).get(row["letter_id"]):
            return None
        if conn.execute("SELECT 1 FROM letter_states WHERE letter_id=? AND box=? AND state='archived'",
                        (row["letter_id"], reader)).fetchone():
            return None                              # Put away: its reader has dealt with it.
        session = cls._session_alert_about(conn, row)
        if not session or session == actor:
            return None                              # Nobody decides an alert about themselves.
        undone = sorted(
            (item["action"] == "review", item["work_ref"])
            for item in work_runnable.runnable_work(conn, session, person=cls._request_person(conn, session))["items"]
            if reader in coord.supervisors(cls, conn, item["project_ref"], about=(session,), operator=operator))
        return {"session": session, "works": [ref for reviewing, ref in undone if not reviewing],
                "reviews": [ref for reviewing, ref in undone if reviewing]}

    def _answer_stop(self, conn, actor, letter_id, choice, reason, act_key, now_ts=None):
        """Whoever an alert about a session reached decides: the session carries on, or its unfinished Work is put on
        hold. The alert may say it stopped, failed, was interrupted, hangs on a command or ran out of quota; the
        answer is the same. What waits for its review cannot be put on hold and stays as it is.

        The alert goes up the chain of command, so having it in a mailbox of your own is the authority."""
        rows = conn.execute(
            "SELECT l.*, s.box, s.state, s.accepted_at FROM letters l JOIN letter_states s USING(letter_id)"
            " WHERE l.letter_id=?", (letter_id,)).fetchall()
        mine = [row for row in rows if row["box"] in work_result.principals(conn, actor)]
        alert = next((ref for row in mine if (ref := self._session_alert_ref(conn, row))), None)
        if not alert:
            return {"refused": "not_a_blocking_letter"}
        operator = self._request_user()
        found = [(row, stop) for row in mine if (stop := self._stop_alert(
            conn, row, self._mail_facts(conn, [row], box=row["box"], now_ts=now_ts, operator=operator),
            row["box"], operator, actor))]
        if not found:
            return {"refused": "stale_stop"}
        # Someone holding two of the mailboxes it reached answers once, for the Work of both.
        stop = {"session": found[0][1]["session"],
                **{part: sorted({ref for _, each in found for ref in each[part]}) for part in ("works", "reviews")}}
        # The mailboxes the alert was written to; a copy passed on says which one it stands in for.
        lines = sorted({(self._delivery_alert_origin(row) or {}).get("unit") or row["box"] for row, _ in found})
        line = ",".join(lines)
        if choice not in ("continue", "pause"):
            return {"refused": "bad_stop_choice"}
        if choice == "pause" and not stop["works"]:
            return {"refused": "nothing_to_pause"}
        said = reason.strip() if isinstance(reason, str) else ""
        out = {"decision": choice, **stop}
        if choice == "continue":
            fact = "session-continue:%s:%s" % (alert, line)
            about = stop["works"] + stop["reviews"]
            undone = ", ".join(about)
            # The letter belongs to a project only if all of it is about that one.
            work_ref = about[0] if len({ref.partition("/")[0] for ref in about}) == 1 else None
            out["sent"] = self.notice_letter(
                "session_continue", [stop["session"]],
                {"by": actor, "works": undone or self.notice_text(stop["session"], "session_alert")["none"],
                 "reason": said or "-"},
                conn=conn, letter_id="session-continue-" + hashlib.sha256(fact.encode()).hexdigest()[:24],
                kind="session.continue", fact_key=fact, now_ts=now_ts,
                work_ref=work_ref)["letter_id"]
        else:
            for work_ref in stop["works"]:
                self._work_update_in_txn(
                    conn, actor, work_ref=work_ref, action="wait", on=actor, stands_in=True, now_ts=now_ts,
                    reason=said or self.notice_text(stop["session"], "session_paused")["reason"].format(
                        by=self._shown_as(conn, actor)),
                    act_key="%s:%s" % (act_key, work_ref))
        # Answered once for that mailbox and everyone it was passed on to: settled like a letter that got its reply,
        # so none of them decides it again and the next trouble writes a letter of its own. A manager of another
        # project who got the same alert still decides for the Work there.
        self._settle_session_alert(conn, alert, lines, now_ts)
        return out

    def _settle_session_alert(self, conn, alert, lines, now_ts=None):
        """Put away an alert about a session in the mailboxes it was written to and every copy passed on from them."""
        copies = [(copy["letter_id"], copy["box"]) for line in lines for copy in self._passed_on(conn, line, refs=[alert])]
        conn.executemany("UPDATE letter_states SET state='archived', updated_at=? WHERE state<>'archived' AND letter_id=? AND box=?",
                         [(self._now(now_ts), *copy) for copy in ((alert, line) for line in lines)]
                         + [(self._now(now_ts), *copy) for copy in copies])
