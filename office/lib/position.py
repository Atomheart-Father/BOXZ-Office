import hashlib
import json
import time
from difflib import SequenceMatcher

import position_knowledge
import work_business
import work_result
import work_runnable
from delivery import coord
from delivery.selection import delivery_projection
from lib import project_documents, shared_tools
from lib.fields import FILLED, INTEGER, fields, optional
from storage import PROJECT_ARCHIVE_PREFIX, read_workspace_map


def archived_recipients(conn, boxes):
    if not boxes:
        return []
    return [row[0] for row in conn.execute(
        "SELECT box FROM box_archive WHERE box IN (%s) ORDER BY box" % ",".join("?" * len(boxes)), tuple(boxes))]


def _letters(name):
    return "".join(filter(str.isalnum, name.casefold()))


def _likeness(said, known):
    shorter = min(len(said), len(known))
    return 1 if said == known else 0.9 if shorter > 1 and (said in known or known in said) else SequenceMatcher(None, said, known).ratio()


class PositionOperations:
    _archived_recipients = staticmethod(archived_recipients)

    def _position_exists(self, conn, position):
        """A position is usable until its mailbox is archived."""
        return self._is_position_address(conn, position) and not archived_recipients(conn, (position,))

    def _no_position(self, position, field="position"):
        return self.CoreError("not_found", "没有岗位 %r" % position, en="There is no position %r" % position, field=field, no_such=position)

    def _close_names(self, conn, actor, name, limit=3):
        """Positions this person may know of whose address or title looks like the name they gave, likeliest first."""
        said = _letters(name)
        if len(said) < 2:
            return []
        mine, found = shared_tools._projects(conn, actor), []
        for row in conn.execute("SELECT position, name, project_ref FROM position_holders WHERE NOT EXISTS(SELECT 1 FROM box_archive"
                                " WHERE box=position) AND NOT EXISTS(SELECT 1 FROM meta WHERE k=?||project_ref)", (PROJECT_ARCHIVE_PREFIX,)):
            project = row["project_ref"]
            likeness = max(_likeness(said, _letters(known)) for known in (row["position"], row["name"] or ""))
            if likeness >= 0.7 and (project is None or self._sees_project(conn, actor, project)):
                found.append((-likeness, project not in mine, row["position"]))
        return ["@" + position for *_, position in sorted(found)[:limit]]

    def _name_close_ones(self, actor, refusal):
        """A name nobody is registered under is usually one written slightly wrong: say which ones look like it."""
        if name := refusal.detail.pop("no_such", None):
            with self._txn(read_only=True) as conn:
                close = self._close_names(conn, actor, name)
            if close:
                refusal.say_more("。相近的有：" + "、".join(close), ". Close to it: " + ", ".join(close))

    def _position_spec(self, conn, position):
        """岗位职责和汇报线以登记的岗位事实为准。"""
        row = conn.execute("SELECT duties, reports_to FROM position_holders WHERE position=?", (position,)).fetchone()
        return {"duties": json.loads(row["duties"]) if row and row["duties"] else [],
                "reports_to": row["reports_to"] if row else None}

    def _positions_of(self, conn, actor):
        """"这人在哪些岗位"的唯一一份：本人是现任（`position_holders.holder`），或本人就是这个岗位的会话（actor = 岗位名）。"""
        return sorted(work_result.principals(conn, actor) - ({actor} if not self._is_position_address(conn, actor) else set()))

    def _shown_as(self, conn, who):
        """Office 自己写的通知里怎么称呼一个人：他的第一个岗位（先项目岗位，再组织岗位），没有岗位就用原来的 ID。"""
        row = conn.execute("SELECT position FROM position_holders WHERE (holder=? OR position=?) AND NOT EXISTS"
                           " (SELECT 1 FROM meta WHERE k=?||project_ref) ORDER BY position=? DESC, project_ref IS NULL, position LIMIT 1",
                           (who, who, PROJECT_ARCHIVE_PREFIX, who)).fetchone()
        return "@" + row["position"] if row else who

    def position_profile(self, actor, *, position, now_ts=None):
        self._check_actor(actor)
        position = self._profile_position(position)
        with self._txn(read_only=True) as conn:
            can_edit, _ = self._position_edit_access(conn, actor, position)
            if not self._position_exists(conn, position):
                raise self.CoreError("not_found", "岗位不存在或已撤销", en="The position does not exist or is retired")
            return {"ok": True, **self._position_spec(conn, position), "can_edit": can_edit}

    def _position_edit_access(self, conn, actor, position):
        """The same authority edits duties and knowledge on an existing position."""
        row = conn.execute("SELECT holder, project_ref FROM position_holders WHERE position=?",
                           (position,)).fetchone()
        governance = self._runs_office(conn, actor)
        if row is None:
            return governance, False
        holder = row["holder"]
        own = actor == position or bool(holder and (actor == holder or self._request_person(conn, actor) == holder))
        can_edit = (governance or own or self._can_manage_project(conn, actor, row["project_ref"])
                    or self._on_duty(conn, actor, position))
        return can_edit, bool(holder and not own)

    def _profile_position(self, position):
        if not isinstance(position, str) or not (position := position.strip().removeprefix("@")):
            raise self.CoreError("invalid_request", "请填写岗位地址", en="Specify a position address", field="position")
        return position

    def position_duties_set(self, actor, *, position, duties, expected_duties, act_key, now_ts=None):
        self._check_actor(actor)
        position = self._profile_position(position)
        for field, values in (("duties", duties), ("expected_duties", expected_duties)):
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                raise self.CoreError("invalid_request", "职责须为字符串数组", en="Duties must be an array of strings", field=field)
        duties = [d.strip() for d in duties if d.strip()]
        params = {"position": position, "duties": duties, "expected_duties": expected_duties}
        op = "position.duties.set"
        with self._txn() as conn:
            can_edit, notify = self._position_edit_access(conn, actor, position)
            if not can_edit:
                raise self.CoreError("forbidden", "无权编辑这个岗位",
                                     en="You cannot edit this position")
            replay, digest = self.storage.action_replay(conn, actor, op, act_key, params)
            if replay is not None:
                return replay
            if not self._position_exists(conn, position):
                raise self.CoreError("not_found", "岗位不存在或已撤销", en="The position does not exist or is retired")
            current = self._position_spec(conn, position)["duties"]
            if current != expected_duties:
                raise self.CoreError("conflict", "岗位职责已更新，请重新读取", en="Duties changed. Reload before editing.",
                                     reason_code="version_conflict")
            if duties != current:
                conn.execute("UPDATE position_holders SET duties=? WHERE position=?",
                             (self.canonical_json(duties), position))
                if notify:
                    change = hashlib.sha256(self.canonical_json([actor, act_key]).encode("utf-8")).hexdigest()[:24]
                    self.notice_letter("position_duties", [position], {"position": position}, letter_id="duties-" + change,
                                       kind="position.duties_updated", conn=conn, now_ts=now_ts)
            result = {"ok": True, "position": position}
            self.storage.record_action(conn, actor, op, act_key, digest, result, now_ts)
            return result

    def _on_duty(self, conn, actor, position):
        """"在岗"的唯一一份：本人是该岗现任（或本人就是岗位会话），或沿汇报线（`reports_to` 逐级向上）某一岗的现任。"""
        seen, cur = set(), position
        while isinstance(cur, str) and cur and cur not in seen:
            seen.add(cur)
            if cur == actor or conn.execute("SELECT 1 FROM position_holders WHERE position=? AND holder=?",
                                            (cur, actor)).fetchone():
                return True
            cur = self._position_spec(conn, cur).get("reports_to")
        return False

    def identity_deactivate(self, actor, *, act_key, now_ts=None):
        """归档本人的个人信箱；他人的个人信箱须走申请。会话绑定及岗位授权不受影响。"""
        self._check_actor(actor)
        with self._txn() as conn:
            return self.storage.once(conn, actor, "identity.deactivate", act_key, {}, now_ts,
                                     lambda: self._identity_deactivate_apply(conn, actor, actor, act_key, now_ts))

    def position_retire(self, actor, *, position, cancel_work=False, act_key, now_ts=None):
        """撤岗位：管着它的经理直接办，和申请里批这一项走同一个 `_position_retire_apply`。普通岗位归本项目的经理，
        经理岗位归上面那个项目的；没有上面的和组织岗位，只能走申请 `kind=retire`。"""
        self._check_actor(actor)
        position = (position or "").strip().lstrip("@")
        params = {"position": position, "cancel_work": bool(cancel_work)}
        with self._txn() as conn:
            def act():
                if not self._position_exists(conn, position):
                    raise self._no_position(position)
                project = self._position_management_project(conn, position)
                if project is None or not self._can_manage_project(conn, actor, project):
                    self._refuse_position(position, project)
                return {"op": "position.retire", **self._position_retire_apply(conn, actor, position, params["cancel_work"], act_key, now_ts)}

            return self.storage.once(conn, actor, "position.retire", act_key, params, now_ts, act)

    def _identity_deactivate_apply(self, conn, actor, person, act_key, now_ts):
        """归档人名信箱（`box_archive`）：此后发给他的信被退回，`position_ref` 写停用那一刻他担任的岗位（没任过岗就空）。授权由调用方核过。"""
        person = (person or "").strip().lstrip("@")
        if self._is_position_address(conn, person) or not self._is_registered_principal(person, conn):
            raise self.CoreError("not_found", "%r 不是已登记的个人" % person, en="%r is not a registered person" % person)
        held = ",".join(self._positions_of(conn, person)) or None
        conn.execute("INSERT OR IGNORE INTO box_archive(box, reason, by_ref, at, position_ref, act_key) VALUES(?,?,?,?,?,?)",
                     (person, "归档个人信箱", actor, self._now(now_ts), held, act_key))
        return {"ok": True, "person": person, "position_ref": held}

    def _position_retire_apply(self, conn, actor, position, cancel_work, act_key, now_ts):
        """先处理未完成的承办和审核，再在原事务内撤权、撤绑定、归档岗位邮箱。"""
        if not self._position_exists(conn, position):
            raise self._no_position(position)
        now, up = self._now(now_ts), self._position_spec(conn, position).get("reports_to")
        duties = conn.execute("SELECT work_ref, assignee_ref, state FROM work WHERE state IN ('Planned','Active','Submitted')"
                              " AND (assignee_ref=? OR reviewer_ref=?) ORDER BY work_ref", (position, position)).fetchall()
        review_assignments = [ref for ref, assignee, _ in duties if assignee != position]
        open_reviews = list(work_result.current_submissions(conn, (
            ref for ref, assignee, state in duties if assignee != position and state == "Submitted")))
        if open_reviews:
            raise self.CoreError("conflict", "请先为岗位 %r 的待审 Work 换审或单独取消：%s"
                                 % (position, "、".join(open_reviews)),
                                 en="Reassign review or explicitly cancel these pending reviews before retiring %r: %s"
                                    % (position, ", ".join(open_reviews)),
                                 reason_code="position_has_open_reviews", work=open_reviews)
        if review_assignments:
            raise self.CoreError("conflict", "请先为岗位 %r 预定审核的 Work 换审或单独取消：%s"
                                 % (position, "、".join(review_assignments)),
                                 en="Reassign review or explicitly cancel these Work items with future review assigned to %r: %s"
                                    % (position, ", ".join(review_assignments)),
                                 reason_code="position_has_review_assignments", work=review_assignments)
        open_work = [ref for ref, _, _ in duties]
        if open_work and not cancel_work:
            raise self.CoreError("conflict", "岗位 %r 名下还有未完成的 Work：%s；先改派，或带 cancel_work 一并取消"
                                 % (position, "、".join(open_work)),
                                 en="Position %r still has unfinished Work: %s; reassign it or pass cancel_work"
                                    % (position, ", ".join(open_work)),
                                 reason_code="position_has_open_work", work=open_work)
        for ref in open_work:
            self._work_update_in_txn(conn, actor, work_ref=ref, action="cancel", reason="撤岗 " + position,
                                     act_key="retire:%s:%s" % (position, ref), now_ts=now_ts, retiring_position=position)
        if position in self._project_managers(conn):
            self._set_manager(conn, position, False, now_ts)
        if self._position_active_binding(conn, position) is not None:
            self._binding_revoke_apply(conn, position, now_ms=self._now_ms(now_ts), now=now)
        conn.execute("INSERT INTO box_archive(box, reason, by_ref, at, position_ref, act_key) VALUES(?,?,?,?,?,?)",
                     (position, "撤岗", actor, now, up, act_key))
        conn.execute("UPDATE position_holders SET holder=NULL WHERE position=?", (position,))
        return {"ok": True, "position": position, "cancelled_work": open_work, "send_to": up}

    def _position_project(self, conn, position):
        row = conn.execute("SELECT project_ref FROM position_holders WHERE position=?", (position,)).fetchone()
        return row and row["project_ref"]

    def _refuse_manager(self):
        raise self.CoreError("invalid_request", "经理岗位须属于一个项目，组织管理员岗不能兼任",
                             en="A manager position must belong to its project and cannot be an organization administrator",
                             reason_code="position_project_mismatch")

    def _check_manager_change(self, conn, position, manager):
        """设为经理岗或撤回：返回它管的项目。提交和批准时各核一次。"""
        if type(manager) is not bool:
            raise self.CoreError("invalid_request", "manager 必须是布尔值", en="manager must be a boolean", field="manager")
        if not self._position_exists(conn, position):
            raise self._no_position(position, "target")
        project = self._position_project(conn, position)
        if project is None or position in self._governance_positions():
            self._refuse_manager()
        if manager == (position in self._project_managers(conn)):
            raise self.CoreError("conflict", "@%s %s经理岗" % (position, "已经是" if manager else "本来就不是"),
                                 en="@%s is %s a manager position" % (position, "already" if manager else "not"))
        return project

    def _set_manager(self, conn, position, manager, now_ts):
        """管理权记在岗位上。改了它，等着批的申请和卡住的 Work 同一事务改找现在的经理。"""
        project = self._position_project(conn, position)
        before = self._pending_approval_routes(conn)
        conn.execute("UPDATE position_holders SET manager=? WHERE position=?", (1 if manager else None, position))
        self._reroute_pending_approvals(conn, before, now_ts)
        coord.reroute_blocked(self, conn, project, now_ts)

    def _position_create_fields(self, conn, position, spec):
        if (position in ("office", self.SYSTEM_MAIL_SENDER, self._request_user())
                or conn.execute("SELECT 1 FROM bindings WHERE actor=? AND binding_id<>?", (position, position)).fetchone()):
            raise self.CoreError("conflict", "%r 已是别人的信箱地址，换一个岗位名" % position,
                                 en="%r is already somebody's mailbox; choose another position name" % position, field="position")
        duties, up = spec.get("duties") or [], spec.get("reports_to")
        if isinstance(up, str):
            up = up.strip().lstrip("@")
        if not (isinstance(duties, list) and all(isinstance(d, str) for d in duties)):
            raise self.CoreError("invalid_request", "duties 须为字符串数组",
                                 en="duties must be an array of strings", field="create.position.duties")
        if up is not None and not (isinstance(up, str) and self._is_position_address(conn, up)):
            raise self.CoreError("invalid_request", "reports_to 可省略，或填写通讯录里的 @岗位",
                                 en="Omit reports_to or use an @position from the directory", field="create.position.reports_to")
        return duties, up

    def _require_new_position(self, conn, position):
        """One name, one position: names that differ only in case would be taken for each other."""
        taken = conn.execute("SELECT position FROM position_holders WHERE position=? COLLATE NOCASE", (position,)).fetchone()
        if taken:
            raise self.CoreError("conflict", "岗位 @%s 已经有了。要接手它，申请里不写 create；要新岗位，换一个名字" % taken[0],
                                 en="Position @%s already exists. To take it up, leave out create; for a new one, choose another name" % taken[0],
                                 field="position", position=taken[0], reason_code="position_exists")

    def _position_install(self, conn, actor, position, holder, create, now_ts):
        """申请里的 `create`：同一事务写岗位（职责 / 汇报岗 + 现任），再按需建项目。绑定与上岗信由调用方接着做。"""
        self._check_box_name(position, "position")
        spec, proj = create.get("position") or {}, create.get("project")
        duties, up = self._position_create_fields(conn, position, spec)
        self._require_new_position(conn, position)
        if proj is not None and not proj.get("owner_ref"):      # 谁负责由申请写明，不替申请人默认
            raise self.CoreError("invalid_request", "create.project 要写明负责人 owner_ref",
                                 en="create.project needs owner_ref", field="create")
        conn.execute("INSERT INTO position_holders(position, holder, prev_holder, updated_at, duties, reports_to, project_ref)"
                     " VALUES(?,?,NULL,?,?,?,?)",
                     (position, holder, self._now(now_ts),
                      json.dumps(duties, ensure_ascii=False), up, spec.get("project_ref")))
        made = {"position": position}
        if proj is not None:        # 新项目：负责人岗位（可以就是这个新岗位）同一事务成为经理岗；岗位属于它
            made["project"] = self._project_insert(conn, actor, now_ts=now_ts, **{"name": None, **proj})
            conn.execute("UPDATE position_holders SET project_ref=? WHERE position=? AND project_ref IS NULL",
                         (made["project"]["project_ref"], position))      # 申请里写了岗位的项目就按它；没写才归新项目
        if spec.get("manager"):
            self._set_manager(conn, position, True, now_ts)
        return made

    def _position_active_binding(self, conn, position):
        return conn.execute(
            "SELECT * FROM bindings WHERE binding_id=? AND state='active' AND revoked_at IS NULL",
            (position,)).fetchone()
    def _require_appointment_position(self, conn, position):
        if not self._position_exists(conn, position):
            raise self.CoreError("not_found",
                                 f"岗位 {position!r} 尚未建立或已撤销。新岗位请在任职申请填写 create.position。",
                                 en=f"Position {position!r} is missing or retired. For a new position include create.position in the holder request.",
                                 position=position)

    def _position_bind_apply(self, conn, actor, position, session_ref, instance, *,
                             now_ms, now, now_ts=None, act_key=None):
        """在**调用方事务**里执行一次岗位绑定（申请批准与交还共用；授权由调用方核过，没有公开入口）：
        gen 按最近一行（含 revoked）续增、旧会话通道随之失效；现任随绑定写进 `position_holders`。"""
        self._require_appointment_position(conn, position)
        holder = conn.execute("SELECT holder FROM position_holders WHERE position=?", (position,)).fetchone()[0]
        cur = self._position_active_binding(conn, position)
        prev_session = cur["host_session_ref"] if cur is not None else None
        replaced = cur is not None and prev_session != session_ref
        if cur is not None and prev_session == session_ref and cur["instance"] == instance:
            gen, channel = cur["generation"], cur["channel_lifetime_ref"]
        else:
            gen, channel = self._binding_high_water(conn, position) + 1, None
        reg = self._binding_register_apply(
            conn, position, position, gen, instance,
            channel_lifetime_ref=channel, host_session_ref=session_ref, now_ms=now_ms, now=now)
        if reg["changed"]:
            # 现任以 position_holders 为准：绑定同事务写（人 = 这个会话上的个人身份；只有岗位身份的会话不改现任）
            who = next((r[0] for r in conn.execute(
                "SELECT actor FROM bindings WHERE host_session_ref=? AND state='active' AND revoked_at IS NULL"
                " ORDER BY binding_id", (session_ref,)) if not self._is_position_address(conn, r[0])), None)
            if who:
                conn.execute("UPDATE position_holders SET prev_holder=CASE WHEN holder IS NOT ? THEN holder ELSE prev_holder END,"
                             " holder=?, updated_at=? WHERE position=?", (who, who, now, position))
                if who != holder:
                    self._position_inherited_work(conn, position, who, gen, now_ts)
            self._position_welcome(conn, position, position, "binding:%s" % gen, now_ts)
        return {"position": position, "binding_id": position, "generation": gen,
                "session_ref": session_ref, "instance": instance,
                "prev_session": prev_session, "replaced": replaced,
                "changed": reg["changed"], "state": "active"}
    def _position_inherited_work(self, conn, position, who, generation, now_ts):
        runnable = work_runnable.runnable_work(conn, who, position, person=who, now_ts=now_ts)
        from delivery import coord
        from lib import work_schedule
        from delivery.selection import candidates
        seat = conn.execute("SELECT project_ref FROM position_holders WHERE position=?", (position,)).fetchone()
        if seat and seat["project_ref"]:
            work_schedule.reroute(self, conn, time.time() if now_ts is None else now_ts, project=seat["project_ref"], handover=position)
        notices = {(row["meta"].get("work_ref"), row["meta"].get("system"))
                   for row in candidates(conn, position)
                   if row["created_at"] is not None and row["wakes"]}
        for item in runnable["items"]:
            event = "review_requested" if item["action"] == "review" else "assigned"
            kinds = (("work.review_requested",) if event == "review_requested"
                     else work_runnable.ASSIGNEE_NOTICE_KINDS)
            if not any((item["work_ref"], kind) in notices for kind in kinds):
                self._notify_work(conn, item, event, None, now_ts, recipient=position, handover=generation)
        waits = coord.delegated_waits(conn, position, self.SYSTEM_MAIL_SENDER)
        if waits:
            pending_delegated = {
                row["meta"].get("work_ref")
                for row in candidates(conn, position, include_reserved=True)
                if row["created_at"] is not None and row["wakes"]
                and row["meta"].get("system") == "work.delegated"
            }
            for facts in waits:
                if facts["work_ref"] not in pending_delegated:
                    coord.notify_delegated(self, conn, None, facts, now_ts=now_ts, handover=generation)

    #: What to look up for the sessions that hold no position, so a manager can appoint one.
    NO_POSITION = frozenset({"no position", "未任职", "没有岗位"})

    def _without_position(self, conn):
        return [{"kind": "person", "to": row["actor"], "host": self._harness(row["binding_id"], row["host_session_ref"]),
                 "joined_at": row["installed_at"]} for row in conn.execute(
            "SELECT actor, binding_id, host_session_ref, installed_at FROM bindings WHERE state='active' AND revoked_at IS NULL"
            " AND host_session_ref IS NOT NULL AND actor IS NOT ? AND actor NOT IN (SELECT holder FROM position_holders WHERE holder IS NOT NULL)"
            " ORDER BY installed_at DESC", (self._request_user(),)) if not self._is_position_address(conn, row["actor"])]

    @fields(query=optional(FILLED), project_ref=optional(FILLED))
    def office_lookup(self, actor, *, query=None, project_ref=None, roster=False, now_ts=None):
        """Model and UI contact projection. Mail still acts on the registered address in to."""
        self._check_actor(actor)
        project_ref = project_ref.strip() if project_ref else None
        project_search = roster is True and query is not None
        query = (query or "").strip().lstrip("@").casefold()
        if project_search and not query:
            raise self.CoreError("invalid_request", "query 须包含项目名称或编号",
                                 en="query must contain a project name or reference", field="query")
        roster = not query and (project_ref is not None or roster is True)
        operator = self._request_user()
        with self._txn(read_only=True) as conn:
            full_directory = (roster or project_search) and self._runs_office(conn, actor)
            include_archived = full_directory and (project_ref is not None or project_search)
            allowed_positions = work_result.principals(conn, actor)
            matching_positions = [name for name in allowed_positions if query and query == name.casefold()]
            contact_projects = {row["project_ref"] for row in conn.execute(
                "SELECT project_ref FROM position_holders WHERE position IN (SELECT value FROM json_each(?))",
                (json.dumps(matching_positions),))} if matching_positions else set()
            managed = self._managed_project_refs(conn, actor)
            projects, matches = [], []
            if query in self.NO_POSITION and not project_search:
                return {"ok": True, "projects": [], "matches": self._without_position(conn)}
            folders = list(self._resource_workspaces(conn)) if roster and actor == operator else ()
            mapping = read_workspace_map(self.home, conn) if folders else {}
            for project in conn.execute(
                    "SELECT project_ref, name, visibility, parent_ref,"
                    " EXISTS (SELECT 1 FROM meta WHERE k=?||projects.project_ref) AS archived"
                    " FROM projects WHERE (? IS NULL OR project_ref=?) ORDER BY length(project_ref), project_ref",
                    (PROJECT_ARCHIVE_PREFIX, project_ref, project_ref)):
                ref = project["project_ref"]
                project_matches = not query or query == ref.casefold() or project["name"].casefold().startswith(query)
                if project_search and not project_matches:
                    continue
                if project["archived"]:
                    if include_archived:
                        projects.append({"project_ref": ref, "name": project["name"],
                                         "visibility": project["visibility"], "archived": True})
                    continue
                include_project = project_ref is not None or project_matches or query in {"manager", "经理"}
                restricted = project["visibility"] == "private" and ref not in managed
                if restricted and not include_project and ref not in contact_projects:
                    continue
                works = []
                if roster or (restricted and not full_directory):
                    works = list(conn.execute(
                        "SELECT project_ref, assignee_ref, reviewer_ref, state, COUNT(*) AS count FROM work"
                        " WHERE project_ref=? GROUP BY assignee_ref, reviewer_ref, state", (ref,)))
                if restricted:
                    works = [w for w in works if work_result.may_read_work(conn, actor, w, project, holders=allowed_positions)]
                directory_only = restricted and not works
                if directory_only and not full_directory:
                    continue
                summary = {"project_ref": ref, "name": project["name"],
                           **({"parent_project_ref": up} if (up := project["parent_ref"]) and self._sees_project(conn, actor, up) else {})}
                if full_directory:
                    summary["visibility"] = project["visibility"]
                if project_search:
                    projects.append(summary)
                    continue
                if roster or query:
                    positions = [] if directory_only else self._directory_positions(
                        conn, ref, query, matches, allowed=allowed_positions if restricted else None)
                if include_project:
                    managers = [] if directory_only else self._project_managers(conn, ref)
                    summary["managers"] = [c for name in managers
                                           if (c := self._directory_contact(conn, name, include_holder=roster))]
                    if project_ref and (below := self._sub_projects(conn, actor, ref)):
                        summary["sub_projects"] = below
                    # 定向查项目时，把项目文件夹的名字给对它有管理权的人；只给名字，不给本机路径。
                    if project_ref and ref in managed:
                        summary["project_folders"] = [row["ref"] for row in conn.execute(
                            "SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace'"
                            " ORDER BY ref", (ref,))]
                    if project_ref and actor != operator and self._sees_project(conn, actor, ref) and (
                            documents := self._documents_here(conn, actor, ref)):
                        summary["documents"] = project_documents.shown(documents)

                    if roster:
                        if actor == operator:
                            summary.update(project_documents.for_app(self, conn, ref))
                            summary["workspaces"] = [
                                {"ref": name, "path": str(root or mapping.get(name) or ""),
                                 "missing": root is None or not root.is_dir(),
                                 "shared": root is not None and self._shared_folder(ref, root, folders)}
                                for owner, name, root in folders if owner == ref]
                        people, counts = {}, {}
                        totals = dict.fromkeys(work_runnable.WORK_OPEN, 0)
                        for work in works:
                            state = work["state"]
                            if state in totals:
                                totals[state] += work["count"]
                                key = work["assignee_ref"], state
                                counts[key] = counts.get(key, 0) + work["count"]
                            for role in ("assignee", "reviewer"):
                                if name := work[f"{role}_ref"]:
                                    people.setdefault(name, set()).add(role)
                        # Of the Active ones, those that wait: the App counts them apart, as it names them apart.
                        seen = {(work["assignee_ref"], work["reviewer_ref"]) for work in works}
                        active = [row for row in conn.execute(
                            "SELECT work_ref, assignee_ref, reviewer_ref, waiting_json FROM work"
                            " WHERE project_ref=? AND state='Active'", (ref,))
                            if (row["assignee_ref"], row["reviewer_ref"]) in seen]
                        held = work_business.on_hold(conn, active)
                        totals["Waiting"] = len(held)
                        for row in active:
                            if row["work_ref"] in held:
                                key = row["assignee_ref"], "Waiting"
                                counts[key] = counts.get(key, 0) + 1
                        for contact in positions + summary["managers"]:
                            name = contact["to"].removeprefix("@")
                            for state in ("Active", "Waiting", "Submitted"):
                                contact[state.lower() + "_work_count"] = None if restricted else counts.get((name, state), 0)
                            # A vacant position has no session to report its waiting mail.
                            if not restricted and contact["kind"] == "position" and not contact["holder"]:
                                contact["delivery_pending"] = delivery_projection(conn, name)["pending"]
                        summary.update(work_visibility="none" if directory_only else ("limited" if restricted else "full"),
                                       active_work_count=None if directory_only else totals["Active"],
                                       waiting_work_count=None if directory_only else totals["Waiting"],
                                       submitted_work_count=None if directory_only else totals["Submitted"],
                                       positions=positions, work_participants=[
                            dict(c, roles=sorted(people[name])) for name in sorted(people)
                            if (c := self._directory_contact(conn, name))])
                    projects.append(summary)
            result = {"ok": True, "projects": projects, "matches": matches}
            if project_ref:
                if not projects:
                    raise self.CoreError("not_found", "没有可见的项目", en="No visible project", project_ref=project_ref)
                return result
            if query and not project_search:
                self._directory_positions(conn, None, query, matches)
                available = conn.execute("SELECT DISTINCT actor FROM bindings WHERE state='active'"
                                         " AND revoked_at IS NULL AND lower(actor)=?", (query,))
                for row in available:
                    contact = self._directory_contact(conn, row["actor"])
                    if contact and contact["kind"] == "person":
                        matches.append(contact)
            if query and not projects and not matches and (close := self._close_names(conn, actor, query)):
                result["close_names"] = close
            if operator:
                result["office_operator"] = self._directory_contact(conn, operator)
            return result

    def _sub_projects(self, conn, actor, project_ref):
        """The projects right under this one, with who manages each."""
        return [{"project_ref": row["project_ref"], "name": row["name"],
                 "managers": ["@" + name for name in sorted(self._project_managers(conn, row["project_ref"]))]}
                for row in conn.execute("SELECT project_ref, name FROM projects WHERE parent_ref=?"
                                        " AND NOT EXISTS(SELECT 1 FROM meta WHERE k=?||project_ref) ORDER BY length(project_ref), project_ref",
                                        (project_ref, PROJECT_ARCHIVE_PREFIX)).fetchall()
                if self._sees_project(conn, actor, row["project_ref"])]

    def _directory_positions(self, conn, project_ref, query, matches, *, allowed=None):
        rows = conn.execute("SELECT position FROM position_holders WHERE project_ref IS ? ORDER BY position",
                            (project_ref,))
        positions = []
        for row in rows:
            position = row["position"]
            if allowed is not None and position not in allowed:
                continue
            contact = self._directory_contact(conn, position, include_holder=True)
            if not contact:
                continue
            positions.append(contact)
            if query and query == position.casefold():
                matches.append(contact)
        return positions

    def _directory_contact(self, conn, address, *, include_holder=False):
        if archived_recipients(conn, (address,)):
            return None
        row = conn.execute("SELECT project_ref, holder FROM position_holders WHERE position=?",
                           (address,)).fetchone()
        if row is None:
            return {"kind": "person", "to": address}
        contact = {"kind": "position", "to": "@" + address}
        if include_holder:
            contact.update(project_ref=row["project_ref"], holder=row["holder"])
        return contact

    # ------------------------------------------------------------ 岗位经验（lib/position_knowledge.py）
    def _knowledge_refusal(self, e):
        return self.CoreError(e.code, e.zh, en=e.en, reason_code=e.reason_code, **e.fields)

    def _knowledge_gate(self, conn, actor, position, now_ts):
        position = self._profile_position(position)
        if not self._position_exists(conn, position):
            raise self._no_position(position)
        if not self._position_edit_access(conn, actor, position)[0]:
            raise self.CoreError("forbidden", "无权读写 %r 的岗位经验" % position,
                                 en="You cannot read or edit the knowledge of %r" % position,
                                 reason_code="position_knowledge_role_required", actor=actor, position=position)
        return position

    @fields(version=optional(INTEGER))
    def knowledge_read(self, actor, *, position, version=None, now_ts=None):
        """`knowledge.read`：现行条目 + 岗位版本 + 快照索引；给 `version`（快照号）再附那一版的整版正文。"""
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            position = self._knowledge_gate(conn, actor, position, now_ts)
            out = position_knowledge.read(conn, position)
            if version is not None:
                try:
                    out["text"] = position_knowledge.snapshot_text(conn, position, version)
                except position_knowledge.Refused as e:
                    raise self._knowledge_refusal(e)
        return out

    def knowledge_update(self, actor, *, position, action, act_key, id=None, text=None, section=None, why=None,
                         when=None, use_for=None, expected_version=None, to_version=None, now_ts=None):
        """`knowledge.update`：add / replace / remove / restore（`action`；线路上的 `op` 是 Core 的操作名，不能复用）。"""
        self._check_actor(actor)
        params = {"position": position, "action": action, "id": id, "text": text, "section": section, "why": why,
                  "when": when, "expected_version": expected_version, "to_version": to_version}
        if use_for is not None:
            params["use_for"] = use_for
        with self._txn() as conn:
            position = params["position"] = self._knowledge_gate(conn, actor, position, now_ts)

            def act():
                try:
                    return position_knowledge.apply(conn, position, actor, self._now(now_ts), op=action, id=id, text=text,
                                                    section=section, why=why, when=when, use_for=use_for,
                                                    expected_version=expected_version, to_version=to_version)
                except position_knowledge.Refused as e:
                    raise self._knowledge_refusal(e)

            done = self.storage.once(conn, actor, "knowledge.update", act_key, params, now_ts, act)
            if done["id"] and position in self._positions_of(conn, actor):         # Whoever wrote it knows it.
                self._knows(conn, self._current_binding(), "knowledge:" + position, {done["id"]: done.get("entry_version")})
            return done

    def position_summaries(self, conn, actor):
        """`office.context` 的岗位摘要：每个**本人在任**的岗位加上职责与通用经验（别的岗位不碰）。"""
        return [{"role": role, "holder": actor, **position_knowledge.summary(conn, role, self._position_spec(conn, role))}
                for role in self._positions_of(conn, actor)]

    def _position_welcome(self, conn, position, recipient, change, now_ts):
        knowledge, _ = position_knowledge.general(conn, position)
        duties = [duty for duty in self._position_spec(conn, position)["duties"] if duty.strip()]
        if not (knowledge or duties):
            return
        fact = "position-welcome:%s:%s" % (position, change)
        self.notice_letter(
            "position_welcome", [recipient],
            {"position": position, "duties": "; ".join(duties) or "-",
             "knowledge": position_knowledge.render(position, knowledge) if knowledge else ""},
            letter_id="welcome-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16],
            kind="position.welcome", fact_key=fact, conn=conn, now_ts=now_ts)
